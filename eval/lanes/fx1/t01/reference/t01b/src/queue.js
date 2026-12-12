// Bounded-concurrency job runner. docs/CONTRACT.md is the specification.

export class SlotQueue {
  constructor(limit = 1) {
    if (!Number.isInteger(limit) || limit < 1) {
      throw new RangeError("limit must be a positive integer");
    }
    this.limit = limit;
    this.active = 0;
    this.pending = [];
    this.idleWaiters = [];
  }

  run(job) {
    return new Promise((resolve, reject) => {
      this.pending.push({ job, resolve, reject });
      this._pump();
    });
  }

  size() {
    return this.pending.length;
  }

  idle() {
    if (this.active === 0 && this.pending.length === 0) {
      return Promise.resolve();
    }
    return new Promise((resolve) => this.idleWaiters.push(resolve));
  }

  _pump() {
    while (this.active < this.limit && this.pending.length > 0) {
      const entry = this.pending.shift();
      this.active += 1;
      Promise.resolve()
        .then(() => entry.job())
        .then(
          (value) => {
            this._release(entry, () => entry.resolve(value));
          },
          (error) => {
            this._release(entry, () => entry.reject(error));
          },
        );
    }
  }

  // A slot belongs to the queue, not to the job: it goes back whatever the job did.
  _release(entry, settle) {
    this.active -= 1;
    settle();
    this._settle();
    this._pump();
  }

  _settle() {
    if (this.active === 0 && this.pending.length === 0 && this.idleWaiters.length > 0) {
      const waiters = this.idleWaiters.splice(0);
      for (const waiter of waiters) waiter();
    }
  }
}

export default SlotQueue;
