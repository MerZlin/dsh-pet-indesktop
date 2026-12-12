// Hidden battery for t02node-ranges, phase 1.
// Derived only from docs/CONTRACT.md: the corners the shipped suite does not sample.
import test from "node:test";
import assert from "node:assert/strict";

import { mergeRanges } from "../src/ranges.js";

test("absorbs a fully contained range", () => {
  assert.deepEqual(mergeRanges([[1, 10], [3, 4]]), [[1, 10]]);
});

test("handles negative endpoints", () => {
  assert.deepEqual(mergeRanges([[-5, -3], [-3, 0]]), [[-5, 0]]);
});

test("keeps a single element", () => {
  assert.deepEqual(mergeRanges([[7, 7]]), [[7, 7]]);
});

test("merges a long touching chain in any order", () => {
  assert.deepEqual(
    mergeRanges([[10, 11], [1, 2], [5, 6], [2, 3], [6, 9], [9, 10], [11, 12]]),
    [[1, 3], [5, 12]],
  );
});

test("does not merge across a one-unit gap", () => {
  assert.deepEqual(mergeRanges([[1, 2], [4, 5]]), [[1, 2], [4, 5]]);
});

test("rejects a non-integer endpoint", () => {
  assert.throws(() => mergeRanges([[1.5, 2]]), RangeError);
});

test("rejects a range that is not a pair", () => {
  assert.throws(() => mergeRanges([[1, 2, 3]]), RangeError);
});
