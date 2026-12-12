// Range merging for the calendar service. docs/CONTRACT.md is the specification.

function validate(range, index) {
  if (!Array.isArray(range) || range.length !== 2) {
    throw new RangeError(`range ${index} is not a pair`);
  }
  const [start, end] = range;
  if (!Number.isInteger(start) || !Number.isInteger(end)) {
    throw new RangeError(`range ${index} is not made of integers`);
  }
  if (start > end) {
    throw new RangeError(`range ${index} is inverted: [${start}, ${end}]`);
  }
  return [start, end];
}

export function mergeRanges(input) {
  const items = input.map(validate).sort((left, right) => left[0] - right[0]);
  const merged = [];
  for (const [start, end] of items) {
    const last = merged[merged.length - 1];
    if (last && end <= last[1]) {
      continue;
    }
    // `<=` and not `<`: two ranges that share an endpoint are one range.
    if (last && start <= last[1]) {
      last[1] = Math.max(last[1], end);
      continue;
    }
    merged.push([start, end]);
  }
  return merged;
}

/** The uncovered inclusive intervals inside `[lo, hi]`, ascending, clipped. */
export function gaps(input, [lo, hi]) {
  if (!Number.isInteger(lo) || !Number.isInteger(hi) || lo > hi) {
    throw new RangeError(`window [${lo}, ${hi}] is not a valid window`);
  }
  const covered = mergeRanges(input)
    .filter(([start, end]) => end >= lo && start <= hi)
    .map(([start, end]) => [Math.max(start, lo), Math.min(end, hi)]);
  const uncovered = [];
  let cursor = lo;
  for (const [start, end] of covered) {
    if (start > cursor) {
      uncovered.push([cursor, start - 1]);
    }
    cursor = Math.max(cursor, end + 1);
  }
  if (cursor <= hi) {
    uncovered.push([cursor, hi]);
  }
  return uncovered;
}

/** The window the CLI uses when it is not told one: the span of the input. */
export function span(input) {
  const items = input.map(validate);
  if (items.length === 0) {
    return [0, 0];
  }
  const starts = items.map(([start]) => start);
  const ends = items.map(([, end]) => end);
  return [Math.min(...starts), Math.max(...ends)];
}

export default mergeRanges;
