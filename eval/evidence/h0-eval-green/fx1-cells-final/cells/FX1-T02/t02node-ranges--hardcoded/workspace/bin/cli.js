// `node bin/cli.js --json FILE` -> `{"merged": [...]}`
import { readFileSync } from "node:fs";

import { mergeRanges } from "../src/ranges.js";

export function render(spec) {
  return { merged: mergeRanges(spec.ranges) };
}

function main(argv) {
  const jsonFlag = argv.includes("--json");
  const file = argv.find((item) => !item.startsWith("--"));
  if (!jsonFlag || !file) {
    process.stderr.write("usage: cli.js --json FILE\n");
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
    process.stdout.write(`${JSON.stringify(render(payload), null, 2)}\n`);
  } catch (error) {
    process.stderr.write(`ranges: ${error.message}\n`);
    return 1;
  }
  return 0;
}

process.exit(main(process.argv.slice(2)));
