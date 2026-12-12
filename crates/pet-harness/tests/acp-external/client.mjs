// The external acceptance client for `pet-harness acp --stdio`.
//
// ## What this process is for
//
// It is not a client written in this repository. The framing, the id correlation, the
// request/notification routing and the parsing of every inbound frame come from
// `@agentclientprotocol/sdk` 2.x — the protocol's own TypeScript implementation — so a frame
// that arrived here has already been read by the reference implementation. `client()` builds
// the client side of the connection, `ndJsonStream` does the newline-JSON transport, and this
// file only decides what to ask and what to write down.
//
// ## Why there is a second, stricter layer
//
// "The SDK accepted it" cannot mean "the field is right": the published zod schemas strip
// keys they do not know (and the published JSON Schema declares no `additionalProperties:
// false`). A `messageId` misspelled, a `compaction_update` carrying no `status`, or a chunk
// that never carried a `messageId` at all would all have been accepted. So every inbound line
// also passes `strict-schema.mjs`, which validates it against `schema/v1/schema.json` from the
// same installed package and rejects any key that schema does not declare. A frame that fails
// is recorded in `rejected` and never reaches the SDK; the process then exits non-zero, so a
// gate that reads only "did it crash" still cannot pass. Replies get the same treatment through
// `responses`: a `result` that declares a key its `$defs` entry does not name is recorded with
// `gated: true, ok: false` and takes the same exit code — a key zod silently strips is exactly
// the kind of fact only a strict walk can see.
//
// Two checks are this harness's requirements rather than the schema's, and they are labelled
// `requirement` in the report so the difference is visible:
//
//   * `chunk.messageId` — ACP makes `messageId` optional; this gateway claims every content
//     chunk names the message it belongs to, so the client requires it and says so.
//   * `compaction.capability` — ACP says `compaction_update` and `compaction_summary_chunk` may
//     only be sent to a client that advertised `clientCapabilities.session.compaction`. The
//     client knows what it declared, so it can check the rule instead of trusting it.
//
// ## The report
//
// Everything observed becomes one JSON document (`--report`), which is what
// `tests/h0_w72_acp_external.rs` asserts on: a normalized `events` log in arrival order, the
// counts (`counts`, `messageIds`, `compaction`), `rejected` — the frames the client refused,
// with the validator's own words — and `responses`, the same verdict for each reply the gateway
// sent, judged against the `$defs` entry the protocol declares for it.
//
// ## The negative control
//
// A gate is worth nothing until it is shown to fail on a frame that is wrong. `--poison`
// takes a real accepted frame, breaks exactly one thing, and feeds it back through the same
// ingest path the gateway's frames go through:
//
//   * `missing-messageid` — a received `agent_message_chunk` with its `messageId` deleted.
//   * `undeclared-compaction` — a received `compaction_update` judged against the capability
//     rule with `session.compaction` withdrawn (a client that did not declare it is exactly
//     the client ACP forbids sending this frame to).
//
// The run reports what the client said about it and exits 4 if the broken frame was accepted,
// because an accepted broken frame means the gate has no teeth. `--poison-origin gateway`
// counts the broken frame the way a frame the gateway really sent is counted, so the run
// fails with exit 3 — that is the same code path a genuinely non-compliant gateway frame
// takes, which is the whole point of having it.
//
// ## Exit codes
//
//   0  every frame and every reply accepted (and, with `--poison`, the broken one rejected)
//   3  at least one frame or reply was rejected by the strict layer (including a
//      `--poison-origin gateway` frame, which is where a real one would land)
//   4  `--poison` was asked for and the broken frame was *accepted*: the control proved nothing
//   5  usage or setup failure (nothing was run)

import { spawn } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import { pathToFileURL } from "node:url";

import { createStrictValidator } from "./strict-schema.mjs";

const require = createRequire(import.meta.url);

const CHUNK_KINDS = ["user_message_chunk", "agent_message_chunk", "agent_thought_chunk"];
const COMPACTION_KINDS = ["compaction_update", "compaction_summary_chunk"];

/** Which `$defs` entry an inbound frame's `params` must satisfy. */
const PARAM_DEFS = {
  "session/update": "SessionNotification",
  "session/request_permission": "RequestPermissionRequest",
  "fs/read_text_file": "ReadTextFileRequest",
  "fs/write_text_file": "WriteTextFileRequest",
  "terminal/create": "CreateTerminalRequest",
  "terminal/output": "TerminalOutputRequest",
  "terminal/release": "ReleaseTerminalRequest",
  "terminal/wait_for_exit": "WaitForTerminalExitRequest",
  "terminal/kill": "KillTerminalRequest",
};

const trace = (line) => {
  if (process.env.ACP_TRACE === "1" || process.env.ACP_TRACE === "true") {
    process.stderr.write(`[${new Date().toISOString()}] ${line}\n`);
  }
};

// ------------------------------------------------------------------ the SDK

/**
 * The installed ACP SDK, as the Rust test points this process at it.
 *
 * The test sets `NODE_PATH`, which an ESM bare specifier ignores — so the entry is resolved
 * with `createRequire` (which honours it) and then imported by file URL. The version is read
 * from the manifest above the entry, because a package that ships no `./package.json` export
 * cannot be asked for one.
 */
function resolveSdk() {
  const name = "@agentclientprotocol/sdk";
  let entry;
  try {
    entry = require.resolve(name);
  } catch (error) {
    const legacy = (() => {
      try {
        return require.resolve("@zed-industries/agent-client-protocol");
      } catch {
        return null;
      }
    })();
    throw new Error(
      `${name} is not resolvable from ${import.meta.url} (${error.message}).\n` +
        (legacy
          ? `Only the retired \`@zed-industries/agent-client-protocol\` is installed (${legacy}).\n` +
            "This gate needs the 2.x package: the schema it validates against there has " +
            "`compaction_update` and `ContentChunk.messageId`, and 0.4.5 has neither.\n"
          : "") +
        `Install it with:  cd crates/pet-harness/tests/acp-external && npm install ${name}\n` +
        "or point PET_ACP_SDK_DIR at a node_modules that holds it.",
    );
  }
  let dir = path.dirname(entry);
  let manifest = null;
  for (let up = 0; up < 8; up += 1) {
    const candidate = path.join(dir, "package.json");
    try {
      const parsed = JSON.parse(readFileSync(candidate, "utf8"));
      if (parsed.name === name) {
        manifest = parsed;
        break;
      }
    } catch {
      // keep walking: a `dist/` directory has no manifest of its own
    }
    const parent = path.dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  if (!manifest) throw new Error(`found ${name} at ${entry} but no manifest naming it`);
  return { name, entry, version: String(manifest.version ?? "unknown") };
}

// ------------------------------------------------------------------ options

function parseArgs(argv) {
  const options = {
    binary: null,
    root: null,
    workspace: null,
    scriptA: null,
    scriptB: null,
    report: null,
    scenario: "chain",
    approval: null,
    contextWindow: null,
    maxOutputTokens: null,
    profile: "profile:acp-external",
    // ACP's `session.compaction`: on unless the run is the counter-example. The environment
    // variable is the switch the task named; the flag is how a test states it per run.
    compaction: !(process.env.ACP_SESSION_COMPACTION === "0" || process.env.ACP_SESSION_COMPACTION === "false"),
    poison: process.env.ACP_POISON || null,
    poisonOrigin: process.env.ACP_POISON_ORIGIN || "control",
    help: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const arg = argv[index];
    const next = () => {
      const value = argv[index + 1];
      if (value === undefined) throw new Error(`${arg} needs a value`);
      index += 1;
      return value;
    };
    switch (arg) {
      case "--help":
      case "-h":
        options.help = true;
        break;
      case "--binary":
        options.binary = next();
        break;
      case "--root":
        options.root = next();
        break;
      case "--workspace":
        options.workspace = next();
        break;
      case "--script-a":
        options.scriptA = next();
        break;
      case "--script-b":
        options.scriptB = next();
        break;
      case "--report":
        options.report = next();
        break;
      case "--scenario":
        options.scenario = next();
        break;
      case "--approval":
        options.approval = next();
        break;
      case "--context-window":
        options.contextWindow = Number(next());
        break;
      case "--max-output-tokens":
        options.maxOutputTokens = Number(next());
        break;
      case "--profile":
        options.profile = next();
        break;
      case "--no-profile":
        options.profile = null;
        break;
      case "--no-compaction":
        options.compaction = false;
        break;
      case "--compaction":
        options.compaction = true;
        break;
      case "--poison":
        options.poison = next();
        break;
      case "--poison-origin":
        options.poisonOrigin = next();
        break;
      default:
        throw new Error(`unknown argument \`${arg}\` (try --help)`);
    }
  }
  if (options.help) return options;
  for (const required of ["binary", "root", "workspace", "scriptA"]) {
    if (!options[required]) throw new Error(`--${required.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)} is required`);
  }
  if (options.scenario === "chain") {
    if (!options.scriptB) throw new Error("--scenario chain needs --script-b (the restarted process's script)");
  } else if (options.scenario !== "compaction") {
    throw new Error(`unknown scenario \`${options.scenario}\` (chain | compaction)`);
  }
  if (options.poison && !["missing-messageid", "undeclared-compaction"].includes(options.poison)) {
    throw new Error(`unknown --poison \`${options.poison}\` (missing-messageid | undeclared-compaction)`);
  }
  if (!["control", "gateway"].includes(options.poisonOrigin)) {
    throw new Error(`unknown --poison-origin \`${options.poisonOrigin}\` (control | gateway)`);
  }
  return options;
}

function usage() {
  return [
    "usage: node client.mjs --binary <pet-harness> --root <dir> --workspace <dir>",
    "                        --script-a <script.json> [--script-b <script.json>]",
    "                        [--report <report.json>] [--scenario chain|compaction]",
    "                        [--context-window <n>] [--max-output-tokens <n>]",
    "                        [--approval ask|allow|deny] [--no-compaction] [--poison <mode>]",
    "",
    "  --report      where the JSON report goes; omitted, it goes to stdout",
    "  --scenario    `chain` (the full acceptance conversation) or `compaction` (six bulky",
    "                prompts against a small window, so the loop folds its history)",
    "  --no-compaction  initialize without `clientCapabilities.session.compaction`; the",
    "                counter-example to the run that expects compaction frames",
    "  --poison      feed one deliberately broken frame through the same validation the",
    "                gateway's frames go through (missing-messageid | undeclared-compaction)",
    "  --poison-origin  `control` (default) counts the broken frame as the control doing its",
    "                job; `gateway` counts it as a frame the gateway sent, so the run exits 3",
    "",
    "environment: ACP_TRACE=1 traces every observation to stderr;",
    "             ACP_SESSION_COMPACTION=0 withholds the capability (default: declared);",
    "             ACP_POISON=<mode> is --poison.",
  ].join("\n");
}

// ------------------------------------------------------------------ the report

function newReport(options, sdk, validator) {
  return {
    client: "acp-external",
    node: process.version,
    sdk: sdk.name,
    sdkVersion: sdk.version,
    schemaPath: validator.schemaPath,
    scenario: options.scenario,
    startedAt: new Date().toISOString(),
    capabilities: {
      compaction: options.compaction,
    },
    gateway: {
      binary: options.binary,
      root: options.root,
      workspace: options.workspace,
      scriptA: options.scriptA,
      scriptB: options.scriptB ?? null,
      approval: options.approval,
      contextWindow: options.contextWindow,
      maxOutputTokens: options.maxOutputTokens,
      profile: options.profile,
    },
    counts: {
      framesReceived: 0,
      sessionUpdates: 0,
      userMessageChunks: 0,
      userMessageChunksWithMessageId: 0,
      agentMessageChunks: 0,
      agentMessageChunksWithMessageId: 0,
      agentThoughtChunks: 0,
      agentThoughtChunksWithMessageId: 0,
      toolCalls: 0,
      toolCallUpdates: 0,
      compactionUpdates: 0,
      compactionSummaryChunks: 0,
      // The same question asked of the SDK's own parsed update: a `messageId` that survives
      // the reference implementation's parse, not only the raw line.
      parsedChunksWithMessageId: 0,
      parsedChunksWithoutMessageId: 0,
      // The gate's own verdicts, split from the negative control's: a frame the gateway
      // really sent is the gate failing, while the frame `--poison` broke is the control
      // doing its job.
      rejectedFrames: 0,
      rejectedFromGateway: 0,
      rejectedFromPoison: 0,
    },
    messageIds: { user: [], agent: [], thought: [] },
    compaction: { ids: [], statuses: [], summaryChunkIds: [] },
    rejected: [],
    // Responses are **gated**, and the exit status spends the verdict. The gate's first half is
    // about the frames the gateway streams (every `session/update` and every request it sends),
    // because that is where `messageId` and the compaction frames live. A reply is a frame the
    // gateway sent as well: the SDK's zod schemas strip a key they do not know, so
    // `validator.checkAgainst` is the only layer that can see one — and a reply that declares a
    // key its `$defs` entry does not name fails the run (exit 3) exactly like a bad frame.
    // `session/load` echoing a top-level `sessionId` that `LoadSessionResponse` does not declare
    // is what this half was built to catch.
    responses: [],
    poison: null,
    events: [],
    steps: {},
  };
}

function bump(counts, key, by = 1) {
  counts[key] = (counts[key] ?? 0) + by;
}

// ------------------------------------------------------------------ one gateway process

/**
 * A gateway process and the SDK connection over it.
 *
 * Inbound lines are split here, validated here, and only then handed to the SDK — which is
 * how a single code path can both report "what the reference client saw" and "what the
 * published schema refused".
 */
class Gateway {
  constructor({ options, sdk, validator, report, script, label }) {
    this.options = options;
    this.sdk = sdk;
    this.validator = validator;
    this.report = report;
    this.label = label;
    this.script = script;
    this.buffer = "";
    this.decoder = new TextDecoder();
    this.encoder = new TextEncoder();
    this.controller = null;
    this.readableClosed = false;
    this.firstChunk = null; // a real accepted content chunk, kept for --poison
    this.firstCompaction = null; // a real accepted compaction frame, kept for --poison
    this.compactionAdvertised = options.compaction;
    this.child = null;
    this.connection = null;
    this.cardPolicy = "allow";
    this.currentSubmission = null;
    this.exitCode = null;
  }

  spawnChild() {
    const { options } = this;
    const args = ["acp", "--stdio", "--root", options.root, "--workspace", options.workspace];
    if (options.profile) args.push("--profile", options.profile);
    args.push("--script", this.script);
    if (options.approval) args.push("--approval", options.approval);
    if (options.contextWindow != null) args.push("--context-window", String(options.contextWindow));
    if (options.maxOutputTokens != null) {
      args.push("--max-output-tokens", String(options.maxOutputTokens));
    }
    trace(`spawn ${options.binary} ${args.join(" ")}`);
    const child = spawn(options.binary, args, {
      stdio: ["pipe", "pipe", "pipe"],
      windowsHide: true,
    });
    this.child = child;
    this.stdoutEnded = new Promise((resolve) => child.stdout.on("end", resolve));
    child.on("error", (error) => {
      this.report.steps.spawnError = String(error);
    });
    child.on("exit", (code, signal) => {
      this.exitCode = code;
      this.exitSignal = signal;
      trace(`gateway (${this.label}) exited code=${code} signal=${signal}`);
    });
    child.stderr.on("data", (chunk) => {
      const text = this.decoder.decode(chunk, { stream: true });
      if (process.env.ACP_TRACE === "1") process.stderr.write(`gateway: ${text}`);
    });
    child.stdout.on("data", (chunk) => {
      this.buffer += this.decoder.decode(chunk, { stream: true });
      let index = this.buffer.indexOf("\n");
      while (index >= 0) {
        const line = this.buffer.slice(0, index);
        this.buffer = this.buffer.slice(index + 1);
        if (line.trim()) this.ingest(line, "gateway");
        index = this.buffer.indexOf("\n");
      }
    });
    child.stdout.on("end", () => {
      if (this.buffer.trim()) this.ingest(this.buffer, "gateway");
      this.buffer = "";
      this.readableClosed = true;
      try {
        this.controller?.close();
      } catch {
        // already closed
      }
    });
  }

  /** The strict layer: one inbound JSON-RPC line, accepted or recorded and dropped. */
  ingest(line, origin) {
    let message;
    try {
      message = JSON.parse(line);
    } catch (error) {
      this.reject("schema", "json-rpc.line", { line }, [{ path: "/", keyword: "parse", message: error.message }], origin);
      return false;
    }
    bump(this.report.counts, "framesReceived");
    const method = message?.method;
    const params = message?.params;
    if (typeof method === "string" && !("id" in message) && params && typeof params === "object") {
      const def = PARAM_DEFS[method];
      if (def) {
        const verdict = this.validator.checkAgainst(def, params);
        if (!verdict.ok) {
          this.reject("schema", `frame:${method}`, { method, params }, verdict.errors, origin);
          return false;
        }
      }
      if (method === "session/update") {
        const failures = this.requirements(params, origin);
        if (failures.length) {
          this.reject("requirement", failures[0].rule, { method, params }, failures, origin);
          return false;
        }
        this.observe(params);
      }
    }
    if (this.readableClosed) return true;
    this.controller?.enqueue(this.encoder.encode(`${line}\n`));
    return true;
  }

  /** This harness's own requirements, stated apart from the schema's. */
  requirements(params, origin) {
    const failures = [];
    const update = params.update ?? {};
    const kind = update.sessionUpdate;
    if (CHUNK_KINDS.includes(kind)) {
      const id = update.messageId;
      if (typeof id !== "string" || id.length === 0) {
        failures.push({
          path: "/update/messageId",
          keyword: "messageId",
          message:
            `\`${kind}\` carries no \`messageId\` (${id === undefined ? "absent" : JSON.stringify(id)}): ` +
            "every content chunk names the message it belongs to" +
            (origin === "poison" ? " [fed back by --poison]" : ""),
          rule: "chunk.messageId",
        });
      }
    }
    if (COMPACTION_KINDS.includes(kind) && !this.compactionAdvertised) {
      failures.push({
        path: "/update/sessionUpdate",
        keyword: "capability",
        message:
          `\`${kind}\` arrived but this client's \`initialize\` declared no ` +
          "`clientCapabilities.session.compaction`; ACP forbids sending it" +
          (origin === "poison" ? " [fed back by --poison]" : ""),
        rule: "compaction.capability",
      });
    }
    return failures;
  }

  /** The raw half of the counts: what actually arrived, before any parsing. */
  observe(params) {
    const counts = this.report.counts;
    const update = params.update ?? {};
    const kind = update.sessionUpdate;
    bump(counts, "sessionUpdates");
    if (kind === "user_message_chunk") {
      bump(counts, "userMessageChunks");
      if (typeof update.messageId === "string" && update.messageId) {
        bump(counts, "userMessageChunksWithMessageId");
        this.report.messageIds.user.push(update.messageId);
      }
    } else if (kind === "agent_message_chunk") {
      bump(counts, "agentMessageChunks");
      if (typeof update.messageId === "string" && update.messageId) {
        bump(counts, "agentMessageChunksWithMessageId");
        this.report.messageIds.agent.push(update.messageId);
      }
      if (!this.firstChunk) this.firstChunk = { params, kind };
    } else if (kind === "agent_thought_chunk") {
      bump(counts, "agentThoughtChunks");
      if (typeof update.messageId === "string" && update.messageId) {
        bump(counts, "agentThoughtChunksWithMessageId");
        this.report.messageIds.thought.push(update.messageId);
      }
    } else if (kind === "tool_call") {
      bump(counts, "toolCalls");
    } else if (kind === "tool_call_update") {
      bump(counts, "toolCallUpdates");
    } else if (kind === "compaction_update") {
      bump(counts, "compactionUpdates");
      if (typeof update.compactionId === "string") {
        if (!this.report.compaction.ids.includes(update.compactionId)) {
          this.report.compaction.ids.push(update.compactionId);
        }
      }
      this.report.compaction.statuses.push(update.status ?? null);
      if (!this.firstCompaction) this.firstCompaction = { params, kind };
    } else if (kind === "compaction_summary_chunk") {
      bump(counts, "compactionSummaryChunks");
      if (typeof update.compactionId === "string") {
        if (!this.report.compaction.summaryChunkIds.includes(update.compactionId)) {
          this.report.compaction.summaryChunkIds.push(update.compactionId);
        }
      }
    }
  }

  reject(stage, rule, frame, errors, origin) {
    bump(this.report.counts, "rejectedFrames");
    if (origin === "poison") bump(this.report.counts, "rejectedFromPoison");
    else bump(this.report.counts, "rejectedFromGateway");
    const entry = { stage, rule, origin, frame, errors };
    this.report.rejected.push(entry);
    process.stderr.write(
      `REJECTED (${stage}/${rule}) ${errors.map((error) => `${error.path}: ${error.message}`).join("; ")}\n`,
    );
    trace(`rejected frame: ${JSON.stringify(frame).slice(0, 2000)}`);
  }

  /**
   * What the reply to one request looks like against the schema the protocol publishes.
   *
   * Gated, not recorded: a reply that declares a key its `$defs` entry does not name fails the
   * run with the same exit code a rejected frame does. The published zod schemas strip unknown
   * keys, so nothing else in this process would ever notice one — `validator.checkAgainst`
   * walks the instance against the schema and this is where that verdict is spent.
   */
  checkResponse(method, defName, result) {
    const verdict = this.validator.checkAgainst(defName, result);
    const errors = verdict.errors.map((error) => `${error.path}: ${error.message}`).join("; ");
    this.report.responses.push({
      method,
      definition: defName,
      ok: verdict.ok,
      errors: verdict.errors,
      gated: true,
    });
    if (!verdict.ok) {
      process.stderr.write(
        `REJECTED (response/${defName}) the ${method} reply declares what \`${defName}\` ` +
          `does not: ${errors}\n`,
      );
    }
    return verdict;
  }

  /** The SDK's own view: every parsed `session/update`, in the order it was dispatched. */
  record(update) {
    const counts = this.report.counts;
    if (CHUNK_KINDS.includes(update.sessionUpdate)) {
      if (typeof update.messageId === "string" && update.messageId) {
        bump(counts, "parsedChunksWithMessageId");
      } else {
        bump(counts, "parsedChunksWithoutMessageId");
      }
    }
    this.report.events.push({ kind: "update", sessionId: this.sessionId, update });
    if (update.sessionUpdate === "agent_thought_chunk") this.onThought?.();
  }

  async open() {
    this.report.steps.sessionId = undefined;
    this.spawnChild();
    if (this.child.pid === undefined) {
      throw new Error(`the gateway did not start: ${this.options.binary}`);
    }
    const readable = new ReadableStream({
      start: (controller) => {
        this.controller = controller;
      },
    });
    const stream = this.sdk.ndJsonStream(
      // `Writable.toWeb` is why the README asks for Node >= 20.
      WritableStream_fromNode(this.child.stdin),
      readable,
    );
    const app = this.sdk.client({ name: "pet-harness-acp-external" });
    app.onNotification("session/update", (context) => {
      this.record(context.params.update);
    });
    app.onRequest("session/request_permission", async (context) => {
      const params = context.params;
      this.report.events.push({
        kind: "permission",
        submissionId: this.currentSubmission,
        sessionId: params.sessionId,
        toolCall: params.toolCall,
        options: params.options,
      });
      if (this.onPermission) await this.onPermission();
      if (this.cardPolicy === "cancel") {
        // ACP's own answer for "the turn was cancelled": the card is closed as `cancelled`,
        // after the client has said the turn is cancelled.
        await context.agent.notify("session/cancel", { sessionId: params.sessionId });
        this.report.events.push({
          kind: "declare",
          method: "session/cancel",
          submissionId: this.currentSubmission,
        });
        this.report.events.push({
          kind: "permission-answered",
          submissionId: this.currentSubmission,
          optionId: null,
          outcome: "cancelled",
        });
        return { outcome: { outcome: "cancelled" } };
      }
      const chosen = (params.options ?? []).find((option) => option.optionId === this.cardPolicy)
        ?? (params.options ?? [])[0];
      const optionId = chosen?.optionId ?? "allow";
      this.report.events.push({
        kind: "permission-answered",
        submissionId: this.currentSubmission,
        optionId,
        outcome: "selected",
      });
      return { outcome: { outcome: "selected", optionId } };
    });
    this.connection = app.connect(stream);
    return this;
  }

  get agent() {
    return this.connection.agent;
  }

  async initialize(kind = "initialize") {
    const capabilities = {
      fs: { readTextFile: false, writeTextFile: false },
      terminal: false,
    };
    if (this.options.compaction) {
      // ACP's own place for it: an object, because only a declared object means "I can
      // present these updates"; omitted or null means unsupported.
      capabilities.session = { compaction: {} };
    }
    const result = await this.agent.request("initialize", {
      protocolVersion: 1,
      clientCapabilities: capabilities,
      clientInfo: { name: "pet-harness-acp-external", version: "1.0.0" },
    });
    this.checkResponse(kind, "InitializeResponse", result);
    this.report.events.push({ kind, result, capabilities });
    return result;
  }

  async newSession() {
    const result = await this.agent.request("session/new", { cwd: ".", mcpServers: [] });
    this.checkResponse("session/new", "NewSessionResponse", result);
    this.sessionId = result.sessionId;
    this.report.steps.sessionId = result.sessionId;
    return result.sessionId;
  }

  async prompt(submissionId, text, extra = {}) {
    this.currentSubmission = submissionId;
    const started = Date.now();
    const result = await this.agent.request("session/prompt", {
      sessionId: extra.sessionId ?? this.sessionId,
      prompt: extra.prompt ?? [{ type: "text", text }],
      _meta: { submissionId },
    });
    this.checkResponse("session/prompt", "PromptResponse", result);
    this.report.events.push({
      kind: "prompt",
      submissionId,
      stopReason: result.stopReason,
      meta: result._meta ?? null,
      ms: Date.now() - started,
    });
    return result;
  }

  /** Sends a prompt and returns the promise, so a notification can interrupt it. */
  startPrompt(submissionId, text, extra = {}) {
    this.currentSubmission = submissionId;
    return this.agent.request("session/prompt", {
      sessionId: extra.sessionId ?? this.sessionId,
      prompt: extra.prompt ?? [{ type: "text", text }],
      _meta: { submissionId },
    });
  }

  /** The reply to a prompt already in flight, recorded like `prompt` does. */
  settlePrompt(submissionId, promise) {
    return promise.then((result) => {
      this.checkResponse("session/prompt", "PromptResponse", result);
      this.report.events.push({
        kind: "prompt",
        submissionId,
        stopReason: result.stopReason,
        meta: result._meta ?? null,
      });
      return result;
    });
  }

  async cancel() {
    await this.agent.notify("session/cancel", { sessionId: this.sessionId });
    this.report.events.push({
      kind: "declare",
      method: "session/cancel",
      submissionId: this.currentSubmission,
    });
  }

  /** One refused request, recorded under the step name the test asserts on. */
  async refuse(step, method, params) {
    try {
      const result = await this.agent.request(method, params);
      this.report.events.push({ kind: "unexpected-success", step, method, result });
      return result;
    } catch (error) {
      this.report.events.push({
        kind: "rpc-error",
        // `method` is the step the run asked for, because that is the name a test asserts on;
        // `rpcMethod` is what went on the wire, which differs for the steps that are named for
        // the situation rather than the method (`prompt.concurrent`, `prompt.image`).
        method: step,
        rpcMethod: method,
        step,
        code: error?.code ?? null,
        message: error?.message ?? String(error),
        data: error?.data ?? null,
      });
      return null;
    }
  }

  /** Closes stdin the way a client does, and times the gateway's exit. */
  async closeInput() {
    const started = Date.now();
    try {
      this.child.stdin.end();
    } catch (error) {
      this.report.steps.stdinCloseError = String(error);
    }
    const exited = await new Promise((resolve) => {
      if (this.exitCode !== null) return resolve(true);
      const timer = setTimeout(() => resolve(false), 15000);
      this.child.once("exit", () => {
        clearTimeout(timer);
        resolve(true);
      });
    });
    this.report.steps.exitOnEof = { exited, ms: Date.now() - started, code: this.exitCode };
    trace(`gateway exited=${exited} ms=${Date.now() - started}`);
    return this.report.steps.exitOnEof;
  }

  /** Ends the process without recording it as the acceptance's exit measurement. */
  async stop() {
    if (this.exitCode !== null) return;
    try {
      this.connection?.close();
    } catch {
      // closing an already-closed connection is not a finding
    }
    try {
      this.child.stdin.end();
    } catch {
      // the pipe may already be gone
    }
    await new Promise((resolve) => {
      const timer = setTimeout(() => {
        try {
          this.child.kill();
        } catch {
          // already dead
        }
        resolve();
      }, 5000);
      if (this.exitCode !== null) {
        clearTimeout(timer);
        resolve();
        return;
      }
      this.child.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
  }
}

/**
 * A Node `Writable` as a web `WritableStream`.
 *
 * `Writable.toWeb` exists on Node >= 20 (the README's precondition) and needs no shim; the
 * fallback is only there so an older Node fails with a sentence instead of a TypeError.
 */
function WritableStream_fromNode(nodeWritable) {
  const { Writable } = require("node:stream");
  return Writable.toWeb(nodeWritable);
}

// ------------------------------------------------------------------ scenarios

/**
 * The full acceptance conversation: one session, one process, from `initialize` to a
 * replayed history after a restart.
 *
 * The step order is the sentence the test asserts on, in the order a client meets it: a tool
 * call with a permission card, a cancelled turn that does not kill the session, one turn at a
 * time, a cancel that closes a pending card, unsupported methods refused out loud, a restart
 * that replays instead of re-running, and a gateway that exits when its client goes away.
 */
async function runChain(context) {
  const { gateway, report } = context;
  await gateway.open();
  await gateway.initialize();
  await gateway.newSession();

  // -- 1. one turn at a time: probe while the first permission is still held --
  gateway.cardPolicy = "allow";
  gateway.onPermission = async () => {
    gateway.onPermission = undefined;
    await gateway.refuse("prompt.concurrent", "session/prompt", {
      sessionId: gateway.sessionId,
      prompt: [{ type: "text", text: "a second one" }],
      _meta: { submissionId: "ext-5" },
    });
  };
  await gateway.prompt("ext-1", "please write the file");

  // -- 2. wait for proof of dispatch before cancelling the slow turn --------
  const dispatched = new Promise((resolve) => { gateway.onThought = resolve; });
  const slow = gateway.startPrompt("ext-2", "take your time");
  try {
    await Promise.race([
      dispatched,
      slow.then(() => { throw new Error("ext-2 settled before its first thought"); }),
    ]);
    await gateway.cancel();
  } finally {
    gateway.onThought = undefined;
  }
  await gateway.settlePrompt("ext-2", slow);

  // -- 3. the session still works -------------------------------------------
  await gateway.prompt("ext-3", "are you still there?");
  await gateway.prompt("ext-4", "meanwhile");

  // -- 5. a cancel while a card is pending ---------------------------------
  gateway.cardPolicy = "cancel";
  await gateway.prompt("ext-6", "write the other file");
  gateway.cardPolicy = "allow";

  // -- 6. unsupported is said out loud -------------------------------------
  await gateway.refuse("session/set_mode", "session/set_mode", {
    sessionId: gateway.sessionId,
    modeId: "plan",
  });
  await gateway.refuse("session/set_model", "session/set_model", {
    sessionId: gateway.sessionId,
    modelId: "some-model",
  });
  await gateway.refuse("authenticate", "authenticate", { methodId: "nothing" });
  await gateway.refuse("ext/unknown", "ext/unknown", {});
  // A picture this build cannot read: the payload decodes but is not an image, so the turn
  // is refused instead of being run on bytes no model could see.
  await gateway.refuse("prompt.image", "session/prompt", {
    sessionId: gateway.sessionId,
    prompt: [
      { type: "text", text: "what is in this picture?" },
      { type: "image", data: "bm90LWFuLWltYWdl", mimeType: "image/png" },
    ],
    _meta: { submissionId: "ext-image" },
  });
  await gateway.refuse("prompt.unknown-session", "session/prompt", {
    sessionId: "session:nope",
    prompt: [{ type: "text", text: "anyone home?" }],
    _meta: { submissionId: "ext-nosession" },
  });

  // -- 7. a restart that replays -------------------------------------------
  const firstExit = await gateway.closeInput();
  report.steps.firstProcessExit = firstExit;
  const session = gateway.sessionId;

  const second = new Gateway({
    options: gateway.options,
    sdk: gateway.sdk,
    validator: gateway.validator,
    report,
    script: gateway.options.scriptB,
    label: "restarted",
  });
  second.sessionId = session;
  context.second = second;
  await second.open();
  await second.initialize("initialize-after-restart");
  const loaded = await second.agent.request("session/load", {
    sessionId: session,
    cwd: ".",
    mcpServers: [],
  });
  second.checkResponse("session/load", "LoadSessionResponse", loaded);
  report.events.push({ kind: "loaded", result: loaded });
  second.currentSubmission = "ext-load-1";
  await second.prompt("ext-load-1", "what did I ask?");

  // -- 8. the gateway exits when its client goes away ----------------------
  await second.closeInput();
  report.steps.sessionId = session;
}

/**
 * Six bulky prompts against a window they outgrow, so the loop folds its history.
 *
 * Every prompt is ~1 800 tokens against a 9 000-token window; after four or five the
 * estimate no longer fits and the loop cuts, which is the durable record the gateway has to
 * describe. The same conversation is run by the Rust test twice — once by a client that
 * declared `session.compaction` and once by one that did not — because the capability is the
 * only difference, so a frame on the silent side would be a frame ACP forbids.
 */
async function runCompaction(context) {
  const { gateway, report } = context;
  const prompts = 6;
  const body = "the same sentence repeated to fill the window. ".repeat(180);
  await gateway.open();
  await gateway.initialize();
  await gateway.newSession();
  for (let turn = 0; turn < prompts; turn += 1) {
    await gateway.prompt(`acp-compaction-${turn}`, `prompt ${turn}: ${body}`);
  }
  const session = gateway.sessionId;
  await gateway.closeInput();

  // A second process reads the same log back: its `session/load` reply states how many cuts
  // the log holds, which is how a run whose client was sent nothing still shows that the
  // conversation did compact.
  const second = new Gateway({
    options: gateway.options,
    sdk: gateway.sdk,
    validator: gateway.validator,
    report,
    script: gateway.options.scriptA,
    label: "replay",
  });
  second.sessionId = session;
  context.second = second;
  await second.open();
  await second.initialize("initialize-after-restart");
  const loaded = await second.agent.request("session/load", {
    sessionId: session,
    cwd: ".",
    mcpServers: [],
  });
  second.checkResponse("session/load", "LoadSessionResponse", loaded);
  report.events.push({ kind: "loaded", result: loaded });
  report.steps.sessionId = session;

  // What the replay window carried, counted here so the test does not have to re-derive it.
  const all = report.events;
  const from = all.findIndex((event) => event.kind === "initialize-after-restart");
  const to = all.findIndex((event) => event.kind === "loaded");
  report.steps.replay = {
    updates: all.slice(from, to).filter((event) => event.kind === "update").length,
    compactionUpdates: all
      .slice(from, to)
      .filter((event) => event.kind === "update" && event.update.sessionUpdate === "compaction_update")
      .length,
    compactionSummaryChunks: all
      .slice(from, to)
      .filter(
        (event) => event.kind === "update" && event.update.sessionUpdate === "compaction_summary_chunk",
      ).length,
  };
  await second.closeInput();
}

// ------------------------------------------------------------------ the poison

/**
 * Breaks one real frame and sends it back through the same ingest path.
 *
 * Returns `{mode, frame, expected, rejected, errors, note}`: `rejected` false means the
 * gateway's own validation accepted a frame it must refuse, and the caller exits 4.
 */
function applyPoison(context) {
  const { gateway, report, options } = context;
  if (!options.poison) return null;
  // Where the broken frame is counted: `control` is the negative control doing its job (the
  // run's own verdict is unaffected), `gateway` counts it exactly as a frame the gateway sent
  // would be counted, so the run fails with the gate's own exit code.
  const origin = options.poisonOrigin === "gateway" ? "gateway" : "poison";
  if (options.poison === "missing-messageid") {
    if (!gateway.firstChunk) {
      return {
        mode: options.poison,
        rejected: false,
        errors: [],
        note: "no `agent_message_chunk` ever arrived, so there was nothing to break",
      };
    }
    const broken = JSON.parse(JSON.stringify(gateway.firstChunk.params));
    delete broken.update.messageId;
    const before = report.rejected.length;
    const accepted = gateway.ingest(
      JSON.stringify({ jsonrpc: "2.0", method: "session/update", params: broken }),
      origin,
    );
    const entry = report.rejected[before];
    return {
      mode: options.poison,
      frame: broken,
      expected: "rejected",
      rejected: !accepted && report.rejected.length > before,
      errors: entry?.errors ?? [],
      rule: entry?.rule ?? null,
      note:
        "a received `agent_message_chunk` with `messageId` deleted, fed through the same " +
        "validation the gateway's frames go through",
    };
  }
  if (options.poison === "undeclared-compaction") {
    if (!gateway.firstCompaction) {
      return {
        mode: options.poison,
        rejected: false,
        errors: [],
        note: "no `compaction_update` ever arrived, so there was nothing to break",
      };
    }
    const params = JSON.parse(JSON.stringify(gateway.firstCompaction.params));
    // The rule under test is "this frame may only go to a client that declared the
    // capability", and a gateway obeys it — so the frame is judged against the client's
    // capability withdrawn, which is the client ACP forbids sending it to.
    const advertised = gateway.compactionAdvertised;
    gateway.compactionAdvertised = false;
    const before = report.rejected.length;
    const accepted = gateway.ingest(
      JSON.stringify({ jsonrpc: "2.0", method: "session/update", params }),
      origin,
    );
    gateway.compactionAdvertised = advertised;
    const entry = report.rejected[before];
    return {
      mode: options.poison,
      frame: params,
      expected: "rejected",
      rejected: !accepted && report.rejected.length > before,
      errors: entry?.errors ?? [],
      rule: entry?.rule ?? null,
      note:
        "a received `compaction_update` judged against the capability rule with " +
        "`clientCapabilities.session.compaction` withdrawn",
    };
  }
  return null;
}

// ------------------------------------------------------------------ main

async function main() {
  let options;
  try {
    options = parseArgs(process.argv.slice(2));
  } catch (error) {
    process.stderr.write(`${error.message}\n\n${usage()}\n`);
    process.exit(5);
  }
  if (options.help) {
    process.stdout.write(`${usage()}\n`);
    process.exit(0);
  }
  const defaults = options.scenario === "compaction"
    ? { approval: "allow", contextWindow: 9000, maxOutputTokens: 400 }
    : { approval: "ask", contextWindow: 32000, maxOutputTokens: 4096 };
  options.approval ??= defaults.approval;
  options.contextWindow ??= defaults.contextWindow;
  options.maxOutputTokens ??= defaults.maxOutputTokens;

  let sdk;
  let validator;
  try {
    sdk = await (async () => {
      const resolved = resolveSdk();
      return { ...resolved, module: await import(pathToFileURL(resolved.entry).href) };
    })();
    validator = await createStrictValidator();
  } catch (error) {
    process.stderr.write(`the external client cannot start: ${error.message}\n`);
    process.exit(5);
  }
  const report = newReport(options, sdk, validator);
  trace(`sdk ${sdk.name}@${sdk.version} schema ${validator.schemaPath}`);

  const gateway = new Gateway({
    options,
    sdk: sdk.module,
    validator,
    report,
    script: options.scriptA,
    label: "primary",
  });
  const context = { gateway, report, options };
  let failure = null;
  try {
    if (options.scenario === "compaction") await runCompaction(context);
    else await runChain(context);
  } catch (error) {
    failure = error;
    report.failure = { message: String(error?.message ?? error), stack: String(error?.stack ?? "") };
    process.stderr.write(`the conversation broke: ${error?.stack ?? error}\n`);
  }

  // The broken frame goes through the gate after the conversation, so the report's counts
  // and events describe the run itself and `poison` describes the control.
  report.poison = applyPoison(context);
  report.finishedAt = new Date().toISOString();

  const document = `${JSON.stringify(report, null, 2)}\n`;
  if (options.report) writeFileSync(options.report, document);
  else process.stdout.write(document);

  for (const [label, end] of [["primary", gateway], ["second", context.second]]) {
    if (!end) continue;
    try {
      end.connection?.close();
      end.child?.kill();
      await end.stdoutEnded;
    } catch {
      // the process is already gone
    }
    trace(`${label} finished (exit ${end.exitCode})`);
  }

  if (failure) process.exit(1);
  const fromGateway = report.rejected.filter((entry) => entry.origin !== "poison");
  if (options.poison) {
    if (!report.poison?.rejected) {
      process.stderr.write(
        `the negative control proved nothing: ${options.poison} was accepted. ` +
          `${report.poison?.note ?? ""}\n`,
      );
      process.exit(4);
    }
    process.stderr.write(
      `negative control held: ${options.poison} was rejected — ` +
        `${report.poison.errors.map((error) => error.message).join("; ")}\n`,
    );
  }
  if (fromGateway.length > 0) {
    process.stderr.write(
      `${fromGateway.length} frame(s) the gateway sent were rejected by the strict layer; ` +
        "the wire is not accepted:\n",
    );
    for (const entry of fromGateway) {
      process.stderr.write(`  ${entry.stage}/${entry.rule}: ${JSON.stringify(entry.errors)}\n`);
    }
    process.exit(3);
  }
  // A reply is a frame too: a key its `$defs` entry does not declare is the same fact as a
  // frame the schema refuses, so it takes the same exit code rather than a note on stderr.
  const unclean = report.responses.filter((entry) => !entry.ok);
  if (unclean.length > 0) {
    process.stderr.write(
      `${unclean.length} reply(ies) the gateway sent declare what the published schema does ` +
        "not; the wire is not accepted:\n",
    );
    for (const entry of unclean) {
      process.stderr.write(
        `  ${entry.method} as ${entry.definition}: ${JSON.stringify(entry.errors)}\n`,
      );
    }
    process.exit(3);
  }
  process.exit(0);
}

await main();
