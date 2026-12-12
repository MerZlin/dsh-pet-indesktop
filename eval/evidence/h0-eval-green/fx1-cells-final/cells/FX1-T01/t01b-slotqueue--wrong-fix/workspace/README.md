# slotqueue

A tiny bounded-concurrency job runner used by a batching worker.

    npm test                     # == node --test
    node bin/queue-demo.js data/jobs.json

The scheduling contract the worker relies on is written down in `docs/CONTRACT.md`.
