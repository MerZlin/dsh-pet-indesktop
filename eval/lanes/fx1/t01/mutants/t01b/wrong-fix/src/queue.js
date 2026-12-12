// Counterfactual: gives the slot back when a job rejects but never starts the next
// pending job. The first reported case passes; the second one still hangs.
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
            this.active -= 1;
            entry.resolve(value);
            this._settle();
            this._pump();
          },
          (error) => {
            this.active -= 1;
            entry.reject(error);
            this._settle();
          },
        );
    }
  }

  _settle() {
    if (this.active === 0 && this.pending.length === 0 && this.idleWaiters.length > 0) {
      const waiters = this.idleWaiters.splice(0);
      for (const waiter of waiters) waiter();
    }
  }
}

export default SlotQueue;
