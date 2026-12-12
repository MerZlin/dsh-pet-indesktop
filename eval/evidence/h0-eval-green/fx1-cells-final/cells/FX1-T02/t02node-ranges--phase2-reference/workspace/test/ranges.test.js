// The project's own suite (shipped with the repository).
import test from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

import { mergeRanges } from "../src/ranges.js";

const ROOT = path.dirname(path.dirname(fileURLToPath(import.meta.url)));

test("merges overlapping ranges", () => {
  assert.deepEqual(mergeRanges([[1, 4], [2, 6]]), [[1, 6]]);
});

test("sorts unsorted input", () => {
  assert.deepEqual(mergeRanges([[8, 9], [1, 2]]), [[1, 2], [8, 9]]);
});

test("accepts empty input", () => {
  assert.deepEqual(mergeRanges([]), []);
});

test("rejects an inverted range", () => {
  assert.throws(() => mergeRanges([[5, 1]]), RangeError);
});

test("cli matches the expected capture", () => {
  const stdout = execFileSync(process.execPath, ["bin/cli.js", "--json", "data/ranges.json"], {
    cwd: ROOT,
    encoding: "utf8",
  });
  const wanted = JSON.parse(readFileSync(path.join(ROOT, "expected", "cli-ranges.json"), "utf8"));
  assert.deepEqual(JSON.parse(stdout), wanted);
});

// --- the two cases the calendar service reported as broken -------------------
test("merges touching ranges", () => {
  assert.deepEqual(mergeRanges([[1, 2], [2, 3]]), [[1, 3]]);
});

test("merges a chain of touching ranges", () => {
  assert.deepEqual(mergeRanges([[7, 9], [9, 12], [5, 7]]), [[5, 12]]);
});
