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

export default mergeRanges;
