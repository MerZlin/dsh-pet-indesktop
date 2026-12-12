# SlotQueue contract (frozen — the batching worker depends on it)

`new SlotQueue(limit)` runs jobs with at most `limit` of them in flight.

`run(job)` returns a promise that settles **with the job's own outcome**:

* the job's value resolves the returned promise;
* the job's rejection rejects it, with the same error.

A slot is taken when a job starts and released **when the job settles — whether it
resolved or rejected**. After a slot is released the queue must start the next pending
job if there is one; a rejected job therefore costs the queue nothing but that job.

`idle()` resolves once no job is running and none is pending. `size()` is the number of
jobs that have not started yet.

Consequences the worker relies on, all of which follow from the two rules above:

* every submitted job starts exactly once, and no job is dropped because an unrelated
  job failed;
* the number of jobs in flight never exceeds `limit`, including when jobs fail;
* the number of settled jobs equals the number of submitted jobs once `idle()` resolves.
