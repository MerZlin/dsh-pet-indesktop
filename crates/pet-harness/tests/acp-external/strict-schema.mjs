// Strict validation of a `session/update` notification against the ACP schema **as the
// protocol publishes it**, for the external acceptance client.
//
// ## Why this file exists
//
// The reference SDK parses what it receives with zod `z.object({...})`, which **strips**
// keys it does not know (zod's default) — and the protocol's own JSON Schema declares no
// `additionalProperties: false` either. So "the SDK accepted it" cannot mean "the field is
// right": a `messageId` misspelled `messageID`, or a `compaction_update` carrying no
// `status`, would have been quietly dropped and the frame would still have "passed".
// A gateway that never sent `messageId` at all would pass the same way.
//
// This module closes that gap with two checks over the same authority:
//
//   1. **Semantics** — `ajv` (draft 2020-12) validates the notification against
//      `schema/v1/schema.json` shipped inside `@agentclientprotocol/sdk`: `const`/`enum`
//      discrimination of `sessionUpdate`, required keys, types, nested content blocks.
//   2. **Unknown keys** — a walk over the instance driven by that same schema node by node
//      rejects any key the schema does not declare, except where the schema says
//      `additionalProperties: true` (ACP's `_meta`). This is the part zod's `strip` hides.
//
// Run directly to check one frame by hand (see the `--help` output):
//   node strict-schema.mjs --notification frame.json     # a SessionNotification's params
//   node strict-schema.mjs --line frame.jsonl            # one full JSON-RPC line

import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const require = createRequire(import.meta.url);

/** The schema the SDK itself ships, resolved the way the client resolves the SDK. */
export function schemaPath() {
  return require.resolve("@agentclientprotocol/sdk/schema/v1/schema.json");
}

/**
 * A validator bound to one copy of the published schema.
 *
 * Returns `{ schemaPath, defs, check(notification) }` where `check` answers
 * `{ ok, errors: [{ path, keyword, message }] }`.
 */
export async function createStrictValidator() {
  const path = schemaPath();
  const schema = JSON.parse(readFileSync(path, "utf8"));
  const defs = schema.$defs;

  // ajv is CommonJS: `require` (unlike an ESM bare specifier) honours NODE_PATH, which is how
  // the Rust test points this process at the vendored copy.
  const Ajv2020 = require("ajv/dist/2020.js");
  const ajv = new Ajv2020({ strict: false, allErrors: true, validateFormats: false });
  // One compiled validator per `sessionUpdate` variant: validating the whole `oneOf` at once
  // answers a malformed `compaction_update` with every other variant's complaints too, and an
  // error nobody can read is an error nobody checks.
  const variants = new Map();
  for (const branch of defs.SessionUpdate.oneOf) {
    const kind = branch.properties?.sessionUpdate?.const;
    if (typeof kind !== "string") continue;
    // `$defs` sits at the root so the branch's `#/$defs/...` references resolve; compiling the
    // bare branch would lose the document they point into.
    const validate = ajv.compile({ ...branch, $defs: defs });
    variants.set(kind, {
      kind,
      validate: (update) => {
        const ok = validate(update);
        return { ok, errors: ok ? [] : (validate.errors ?? []) };
      },
    });
  }

  const deref = (node) => {
    let current = node;
    while (current && current.$ref) {
      const name = current.$ref.replace(/^#\/\$defs\//, "");
      current = defs[name];
    }
    return current;
  };

  /** The keys one schema node allows at one instance position, plus the sub-schema of each. */
  function declaredKeys(node, value) {
    node = deref(node);
    const props = new Map();
    let open = node.additionalProperties === true || typeof node.additionalProperties === "object";

    const absorb = (otherNode) => {
      const other = declaredKeys(otherNode, value);
      for (const [key, sub] of other.props) {
        if (!props.has(key)) props.set(key, sub);
      }
      open = open || other.open;
    };

    for (const [key, sub] of Object.entries(node.properties ?? {})) props.set(key, sub);
    for (const sub of node.allOf ?? []) absorb(sub);

    const branches = node.oneOf ?? node.anyOf;
    if (branches) {
      // ACP publishes its unions with `discriminator`; honour it so a misspelled key inside
      // `compaction_update` is judged against `CompactionUpdate` alone instead of the union
      // of every update's keys (which would accept far too much).
      const property = node.discriminator?.propertyName;
      const picked = property
        ? branches.find((branch) => {
            const candidate = deref(branch)?.properties?.[property];
            return candidate && "const" in candidate && candidate.const === value[property];
          })
        : undefined;
      if (picked) absorb(picked);
      else for (const branch of branches) absorb(branch);
    }

    // "An object, no declared keys" states nothing about keys, so it cannot reject any: only
    // a node that lists `properties` is closed against unknown ones.
    if (props.size === 0) open = true;
    return { props, open };
  }

  function walk(node, value, path, errors, depth) {
    if (value === null || value === undefined || depth > 48) return;
    node = deref(node);
    if (Array.isArray(value)) {
      const items = node.items ?? (node.allOf ?? []).map(deref).find((sub) => sub?.items)?.items;
      if (items) value.forEach((item, index) => walk(items, item, `${path}[${index}]`, errors, depth + 1));
      return;
    }
    if (typeof value !== "object") return;

    const { props, open } = declaredKeys(node, value);
    for (const [key, sub] of Object.entries(value)) {
      if (!props.has(key)) {
        if (!open) {
          const label = node.title ? ` (${node.title})` : "";
          errors.push({
            path: `${path}/${key}`,
            keyword: "unknownKey",
            message: `unexpected key \`${key}\`${label}: the published schema declares no such field`,
          });
        }
        continue;
      }
      walk(props.get(key), sub, `${path}/${key}`, errors, depth + 1);
    }
  }

  // Compiled on demand, once per `$defs` entry: ajv keys its schema cache by object identity,
  // so compiling the same branch twice would be a duplicate-schema throw, not a second check.
  const compiledRefs = new Map();

  /**
   * One inbound frame's `params`, checked against the `$defs` entry the protocol names for it.
   *
   * `check` below is the `session/update` shape; this is the same two checks for any other
   * frame a client is sent (`RequestPermissionRequest`, `ReadTextFileRequest`, …).
   */
  function checkAgainst(defName, value) {
    if (!defs[defName]) {
      return {
        ok: false,
        errors: [
          {
            path: "/",
            keyword: "unknownDefinition",
            message: `the published schema has no \`${defName}\``,
          },
        ],
      };
    }
    let validate = compiledRefs.get(defName);
    if (!validate) {
      validate = ajv.compile({ $ref: `#/$defs/${defName}`, $defs: defs });
      compiledRefs.set(defName, validate);
    }
    const errors = [];
    if (!validate(value)) {
      for (const error of validate.errors ?? []) {
        errors.push({
          path: error.instancePath || "/",
          keyword: error.keyword,
          message: error.params?.missingProperty
            ? `${error.message}: \`${error.params.missingProperty}\``
            : error.message,
        });
      }
    }
    walk({ $ref: `#/$defs/${defName}` }, value, "", errors, 0);
    return { ok: errors.length === 0, errors };
  }

  return {
    schemaPath: path,
    /** Every `sessionUpdate` the published schema names, in schema order. */
    kinds: [...variants.keys()],
    /** The `$defs` names this validator can check a frame against. */
    definitions: Object.keys(defs),
    checkAgainst,
    check(notification) {
      const errors = [];
      if (notification === null || typeof notification !== "object" || Array.isArray(notification)) {
        return { ok: false, errors: [{ path: "/", keyword: "type", message: "a SessionNotification must be an object" }] };
      }
      if (typeof notification.sessionId !== "string") {
        errors.push({ path: "/sessionId", keyword: "type", message: "`sessionId` must be a string" });
      }
      const update = notification.update;
      if (update === null || typeof update !== "object" || Array.isArray(update)) {
        errors.push({ path: "/update", keyword: "type", message: "`update` must be an object" });
      } else {
        const variant = variants.get(update.sessionUpdate);
        if (!variant) {
          errors.push({
            path: "/update/sessionUpdate",
            keyword: "unknownVariant",
            message: `\`${update.sessionUpdate}\` is not a \`sessionUpdate\` the published schema names`,
          });
        } else {
          const verdict = variant.validate(update);
          for (const error of verdict.errors) {
            errors.push({
              path: `/update${error.instancePath}`,
              keyword: error.keyword,
              message: error.params?.missingProperty
                ? `${error.message}: \`${error.params.missingProperty}\``
                : error.message,
            });
          }
        }
      }
      walk({ $ref: "#/$defs/SessionNotification" }, notification, "", errors, 0);
      return { ok: errors.length === 0, errors };
    },
  };
}

// ---------------------------------------------------------------- by hand

async function main() {
  const [, , flag, ...rest] = process.argv;
  if (flag !== "--notification" && flag !== "--line") {
    console.error(
      "usage: node strict-schema.mjs --notification <frame.json> | --line <frame.jsonl>\n" +
        "  --notification  validate a SessionNotification's `params` object\n" +
        "  --line          validate one full JSON-RPC line (its `params` are checked)\n" +
        "exit: 0 accepted, 2 rejected, 3 usage/read failure",
    );
    process.exit(3);
  }
  const file = rest[0];
  if (!file) {
    console.error("missing file");
    process.exit(3);
  }
  let raw;
  try {
    raw = readFileSync(file, "utf8");
  } catch (error) {
    console.error(`cannot read ${file}: ${error.message}`);
    process.exit(3);
  }
  let notification;
  try {
    const parsed = JSON.parse(raw);
    notification = flag === "--line" ? parsed.params : parsed;
  } catch (error) {
    console.error(`not JSON: ${error.message}`);
    process.exit(2);
  }
  const validator = await createStrictValidator();
  const verdict = validator.check(notification);
  console.error(`schema: ${validator.schemaPath}`);
  if (verdict.ok) {
    console.log("ACCEPTED");
    process.exit(0);
  }
  for (const error of verdict.errors) console.log(`REJECTED ${error.path}: ${error.message}`);

  process.exit(2);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) main();
