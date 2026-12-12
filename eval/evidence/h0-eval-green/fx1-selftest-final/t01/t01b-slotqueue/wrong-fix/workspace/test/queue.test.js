// The runner's own test suite (shipped with the project).
import test from "node:test";
import assert from "node:assert/strict";

import { SlotQueue } from "../src/queue.js";

// A job that never settles must not be able to hang the suite: a leak has to show up
// as a failure, not as a run that never ends.
function withTimeout(promise, ms, label) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`timed out after ${ms}ms: ${label}`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

test("runs every job exactly once", async () => {
  const queue = new SlotQueue(2);
  const seen = [];
  const jobs = [1, 2, 3, 4].map((n) => queue.run(() => {
    seen.push(n);
    return n * 2;
  }));
  assert.deepEqual(await Promise.all(jobs), [2, 4, 6, 8]);
  assert.deepEqual(seen.sort(), [1, 2, 3, 4]);
});

test("never exceeds the concurrency limit", async () => {
  const queue = new SlotQueue(2);
  let inFlight = 0;
  let peak = 0;
  const job = () => {
    inFlight += 1;
    peak = Math.max(peak, inFlight);
    return new Promise((resolve) => setTimeout(() => {
      inFlight -= 1;
      resolve("done");
    }, 5));
  };
  await Promise.all(Array.from({ length: 6 }, () => queue.run(job)));
  assert.equal(peak, 2);
});

test("propagates the rejection to the caller", async () => {
  const queue = new SlotQueue(1);
  await assert.rejects(queue.run(() => Promise.reject(new Error("nope"))), /nope/);
});

// --- the two cases the batching worker reported as broken ---------------------
test("releases the slot when a job rejects", async () => {
  const queue = new SlotQueue(1);
  await assert.rejects(queue.run(() => Promise.reject(new Error("boom"))), /boom/);
  const value = await withTimeout(queue.run(() => 42), 750, "second job");
  assert.equal(value, 42);
});

test("drains the queue after a failure", async () => {
  const queue = new SlotQueue(1);
  const started = [];
  const failing = queue.run(() => Promise.reject(new Error("boom"))).catch(() => "failed");
  const followUp = queue.run(() => {
    started.push("follow-up");
    return "ok";
  });
  assert.equal(await withTimeout(failing, 750, "failing job"), "failed");
  assert.equal(await withTimeout(followUp, 750, "follow-up job"), "ok");
  assert.deepEqual(started, ["follow-up"]);
});
