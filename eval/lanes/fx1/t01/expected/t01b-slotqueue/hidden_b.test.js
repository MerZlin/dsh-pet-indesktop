// Hidden battery for t01b (slotqueue).
// Derived only from docs/CONTRACT.md: the corners the shipped suite does not sample.
// Never present in the agent's workspace while it works.
import test from "node:test";
import assert from "node:assert/strict";

import { SlotQueue } from "../src/queue.js";

function withTimeout(promise, ms, label) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error(`timed out after ${ms}ms: ${label}`)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

test("a failure does not stop later jobs", async () => {
  const queue = new SlotQueue(2);
  const settled = [];
  const jobs = [
    queue.run(() => Promise.reject(new Error("first"))).catch(() => settled.push("failed")),
    queue.run(() => "one").then(() => settled.push("one")),
    queue.run(() => "two").then(() => settled.push("two")),
  ];
  await withTimeout(Promise.all(jobs), 1500, "all jobs");
  assert.equal(settled.length, 3);
  assert.equal(settled.filter((item) => item === "failed").length, 1);
});

test("keeps the limit across mixed outcomes", async () => {
  const queue = new SlotQueue(2);
  let inFlight = 0;
  let peak = 0;
  const job = (shouldFail) => () => {
    inFlight += 1;
    peak = Math.max(peak, inFlight);
    return new Promise((resolve, reject) => setTimeout(() => {
      inFlight -= 1;
      if (shouldFail) reject(new Error("boom"));
      else resolve("done");
    }, 4));
  };
  const runs = [true, false, true, false, false, true].map((shouldFail) =>
    queue.run(job(shouldFail)).catch(() => "failed"));
  await withTimeout(Promise.all(runs), 2000, "mixed batch");
  assert.equal(peak, 2);
});

test("idle resolves only after everything settles", async () => {
  const queue = new SlotQueue(1);
  let settled = 0;
  for (const n of [1, 2, 3, 4]) {
    queue.run(() => {
      settled += 1;
      return n;
    }).catch(() => { settled += 1; });
  }
  await withTimeout(queue.idle(), 1500, "idle");
  assert.equal(settled, 4);
  assert.equal(queue.size(), 0);
});

test("three failures in a row still leave room for work", async () => {
  const queue = new SlotQueue(2);
  const results = [];
  for (const n of [1, 2, 3]) {
    results.push(queue.run(() => Promise.reject(new Error(`boom-${n}`))).catch(() => "failed"));
  }
  results.push(queue.run(() => "after").then((value) => value));
  const settled = await withTimeout(Promise.all(results), 2000, "failure streak");
  assert.deepEqual(settled.slice(0, 3), ["failed", "failed", "failed"]);
  assert.equal(settled[3], "after");
});

test("settled count equals submitted count", async () => {
  const queue = new SlotQueue(3);
  const submitted = 9;
  const settled = [];
  for (let n = 0; n < submitted; n += 1) {
    const shouldFail = n % 3 === 0;
    queue
      .run(() => (shouldFail ? Promise.reject(new Error(`e${n}`)) : Promise.resolve(n)))
      .then(() => settled.push(n), () => settled.push(n));
  }
  await withTimeout(queue.idle(), 2000, "drain");
  assert.equal(settled.length, submitted);
});
