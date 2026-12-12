# sensorpipe data contract

Everything below is the contract the tests and the report are written against. If the
code and this document disagree, this document wins.

## 1. Input CSV

Three columns, header required, order free:

| column | type | meaning |
|---|---|---|
| `ts` | integer | reading time, epoch **seconds** |
| `sensor` | text | sensor name, free form, no spaces |
| `value` | float | the reading |

Rows may arrive in any order. Duplicate `ts` values are allowed. Blank lines are
ignored by the CSV reader. A row that cannot be parsed is an unusable input (§5).

An empty sample (header only, or no rows at all) is valid data, not an error.

## 2. Windows

`--width <seconds>` is the window width, a positive integer.

* Windows are half-open: `[start, start + width)`.
* The first window starts at the **earliest reading's `ts`** (the origin).
* Windows are consecutive: each one starts where the previous one ended.
* The last window is the one that holds the latest reading. Nothing is emitted after it.
* A window that contains no readings is **kept**, with `count=0`, so that a gap in the
  data is visible in the report. (Consequence: windows always cover the whole span
  contiguously and there are no holes in the window list.)
* Every reading belongs to exactly one window.

## 3. Statistics

For a sample of `n >= 1` values:

* `mean` — arithmetic mean.
* `p50`, `p95`, `p99` — **nearest-rank** percentiles. With the sample sorted
  ascending, `rank = ceil(pct / 100 * n)` (1-based, `rank` in `1..n`), and the answer is
  the value at that position. No interpolation.

`p50` of `[1, 2]` is therefore `1`, and `p95` of twelve values is the largest of them.

## 4. Report

### 4.1 Text (default)

    SENSOR REPORT v1
    readings <n>
    window <start> <end> <sensor> count=<c> mean=<m> p50=<p> p95=<p>
    ...
    window <start> <end> - count=0 mean=- p50=- p95=-
    ...
    sensor <name> count=<c> mean=<m> p50=<p> p95=<p>
    ...

* Line 1 and line 2 are always present.
* One `window` line per (window, sensor) that has readings, windows in list order and
  sensors sorted by name inside a window.
* A window with no readings at all is one line with `-` in the sensor slot and `-` in
  place of each statistic.
* `mean`, `p50`, `p95` are printed with exactly three decimals.
* Then one `sensor <name>` line per sensor, sorted by name, aggregating the whole
  sample.
* Trailing newline after the last line.

### 4.2 JSON (`--format json`)

One JSON object on stdout:

    {
      "readings": <n>,
      "windows": [
        {"start": <int>, "end": <int>, "sensor": <name|null>, "count": <int>,
         "mean": <float|null>, "p50": <float|null>, "p95": <float|null>, "p99": <float|null>}
      ],
      "sensors": [
        {"sensor": <name>, "count": <int>, "mean": <float>, "p50": <float>,
         "p95": <float>, "p99": <float>}
      ]
    }

* `windows` keeps the text report's order and granularity; an empty window is one entry
  with `"sensor": null`, `"count": 0` and `null` for all four statistics.
* `sensors` holds the whole-sample per-sensor aggregate, sorted by name, and is `[]`
  when there are no readings.
* Statistics are rounded to three decimals, as in the text report.

`--min-count <n>` filters the report; the default is `1`, which filters nothing. With
`n >= 2`, every `windows` and `sensors` entry whose `count` is smaller than `n` is
dropped — which also drops the empty windows of a gap. It never changes the `readings`
total. A negative `n` is an unusable input (§5).

## 5. Exit codes

| code | meaning |
|---|---|
| `0` | report written to stdout |
| `2` | unusable input: unreadable file, missing column, unparsable row, `--width` not positive, `--min-count` negative |
