// Deterministic batch runner used by the worker's smoke script.
//   node bin/queue-demo.js data/jobs.json
// Prints the jobs that settled, in settlement order, as JSON. A job that never starts
// is missing from both lists -- which is exactly what a stuck queue looks like.
import { readFileSync } from "node:fs";

import { SlotQueue } from "../src/queue.js";

const DEADLINE_MS = 2000;

async function main() {
  const path = process.argv[2];
  if (!path) {
    process.stderr.write("usage: queue-demo.js JOBS.json\n");
    return 2;
  }
  const spec = JSON.parse(readFileSync(path, "utf8"));
  const queue = new SlotQueue(spec.limit);
  const completed = [];
  const failed = [];

  const runs = spec.jobs.map((job) =>
    queue
      .run(() => (job.fail ? Promise.reject(new Error(job.id)) : Promise.resolve(job.id)))
      .then(
        (id) => completed.push(id),
        (error) => failed.push(String(error.message)),
      ),
  );

  // The batch has a deadline: a job that never starts is reported, not waited on.
  let handle;
  const deadline = new Promise((resolve) => {
    handle = setTimeout(() => resolve("<stuck>"), DEADLINE_MS);
    if (typeof handle.unref === "function") handle.unref();
  });
  const outcomes = await Promise.all(runs.map((run) => Promise.race([run, deadline])));
  clearTimeout(handle);

  const stuck = outcomes.includes("<stuck>");
  process.stdout.write(`${JSON.stringify({ completed, failed, stuck }, null, 2)}\n`);
  return stuck ? 1 : 0;
}

process.exit(await main());
