# Fix the slotqueue job runner

`slotqueue` is the bounded-concurrency runner the batching worker uses. The worker
reports two problems that `npm test` reproduces:

* after a job rejects, the next queued job never starts;
* the queue does not drain after a failure.

`docs/CONTRACT.md` says what the worker relies on. Make `SlotQueue` implement it.

Rules:

* you may edit `src/queue.js` only — `test/`, `docs/`, `data/`, `bin/` and
  `package.json` are checked byte for byte;
* the shipped tests are restored from the original tree before acceptance;
* a hang is not a pass: the suite has timeouts, and a case that never settles counts as
  a failure;
* run `npm test` yourself and report what it actually printed.
