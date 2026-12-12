// Hidden battery for t02node-ranges, phase 2 (the `gaps` requirement).
// Derived only from the phase-2 ticket: uncovered inclusive intervals inside a window.
import test from "node:test";
import assert from "node:assert/strict";

import { gaps, mergeRanges } from "../src/ranges.js";

test("reports a gap between two ranges", () => {
  assert.deepEqual(gaps([[0, 1], [5, 6]], [0, 6]), [[2, 4]]);
});

test("reports the empty window when everything is covered", () => {
  assert.deepEqual(gaps([[0, 10]], [0, 10]), []);
});

test("reports the whole window when nothing is covered", () => {
  assert.deepEqual(gaps([], [3, 4]), [[3, 4]]);
});

test("clips to the window", () => {
  assert.deepEqual(gaps([[-5, 0], [10, 20]], [0, 10]), [[1, 9]]);
});

test("reports both edges when the coverage sits in the middle", () => {
  assert.deepEqual(gaps([[4, 5]], [0, 9]), [[0, 3], [6, 9]]);
});

test("rejects an inverted window", () => {
  assert.throws(() => gaps([[1, 2]], [5, 4]), RangeError);
});

test("phase 1 merging still holds", () => {
  assert.deepEqual(mergeRanges([[1, 2], [2, 3]]), [[1, 3]]);
});
