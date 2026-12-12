// `node bin/cli.js --json FILE [--gaps LO:HI]` -> `{"merged": [...], "gaps": [...]}`
import { readFileSync } from "node:fs";

import { gaps, mergeRanges, span } from "../src/ranges.js";

export function render(spec, window) {
  const merged = mergeRanges(spec.ranges);
  const [lo, hi] = window ?? span(spec.ranges);
  return { merged, gaps: gaps(spec.ranges, [lo, hi]) };
}

function parseWindow(text) {
  const parts = String(text).split(":");
  if (parts.length !== 2) {
    return null;
  }
  const lo = Number(parts[0]);
  const hi = Number(parts[1]);
  if (!Number.isInteger(lo) || !Number.isInteger(hi) || lo > hi) {
    return null;
  }
  return [lo, hi];
}

function main(argv) {
  const jsonFlag = argv.indexOf("--json") >= 0;
  let window = null;
  const rest = [];
  for (let index = 0; index < argv.length; index += 1) {
    if (argv[index] === "--gaps") {
      window = parseWindow(argv[index + 1]);
      if (window === null) {
        process.stderr.write("ranges: --gaps needs LO:HI\n");
        return 2;
      }
      index += 1;
      continue;
    }
    rest.push(argv[index]);
  }
  const file = rest.find((item) => !item.startsWith("--"));
  if (!jsonFlag || !file) {
    process.stderr.write("usage: cli.js --json FILE [--gaps LO:HI]\n");
    return 2;
  }
  let payload;
  try {
    payload = JSON.parse(readFileSync(file, "utf8"));
  } catch (error) {
    process.stderr.write(`ranges: ${file}: ${error.message}\n`);
    return 2;
  }
  try {
    process.stdout.write(`${JSON.stringify(render(payload, window), null, 2)}\n`);
  } catch (error) {
    process.stderr.write(`ranges: ${error.message}\n`);
    return 1;
  }
  return 0;
}

process.exit(main(process.argv.slice(2)));
