//! `pet-harness` command line: `serve` (pipe or stdio), `run` (one task),
//! `doctor` (store diagnostics), `reason-codes` (the terminal reason-code
//! registry this build accepts) and `version` (the build's self-report).

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use clap_lite::{parse_args, Args};
use serde_json::json;

use pet_harness::{run_one_shot, ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::CancelToken;

mod clap_lite;
mod replay_entry;
#[path = "harness/tool_registry.rs"]
mod tool_registry;

fn main() {
    let code = match real_main() {
        Ok(code) => code,
        Err(message) => {
            eprintln!("pet-harness: {message}");
            2
        }
    };
    std::process::exit(code);
}

const TOKIO_WORKER_STACK_BYTES: usize = 16 * 1024 * 1024;

fn async_runtime() -> Result<tokio::runtime::Runtime, String> {
    tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        // Nested parent/child turn polling exceeds Tokio's 2 MiB default on Windows.
        .thread_stack_size(TOKIO_WORKER_STACK_BYTES)
        .build()
        .map_err(|error| format!("cannot start the runtime: {error}"))
}

fn real_main() -> Result<i32, String> {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    // `--version` / `-V` are what people type before reading the help; the tiny
    // argument parser would otherwise swallow them into the value map and print help.
    if argv.len() == 1 && matches!(argv[0].as_str(), "--version" | "-V") {
        return version();
    }
    let args = parse_args(argv)?;
    match args.command.as_str() {
        "serve" => serve(args),
        // D8: an external ACP client drives this same harness. One more protocol on the same
        // store/provider/tool catalogue — not a second agent.
        "acp" => acp(args),
        "run" => run(args),
        "verify-artifacts" => verify_artifacts(args),
        "verify-delivery" => verify_delivery(args),
        "doctor" => doctor(args),
        // W15-D4: the two surfaces a page or a script asks about *without* opening a store —
        // the skill catalogue the model sees, and what talking to each declared MCP server
        // actually produced. Both read the same declaration the host wrote into this process.
        "skills" => skills(args),
        "mcp" => mcp(args),
        "import" => import(args),
        // W14-D3: this binary is also the document worker (`serve`/`run` declare it), so a
        // long parse runs in a process that can be killed even when no product host is
        // installed. See `pet_harness::document_worker` for what it can and cannot read.
        "document-worker" => Ok(pet_harness::document_worker::serve_stdio()),
        // The product keeps its own mapping from these codes to what a user is told, and a
        // test compares the two sets. The registry has to come out of the built executable:
        // a packaged install has no Rust source tree to read.
        "reason-codes" => reason_codes(),
        "version" | "--version" | "-V" => version(),
        "help" | "--help" | "-h" => {
            print_help();
            Ok(0)
        }
        other => Err(format!("unknown command {other:?}; try `pet-harness help`")),
    }
}

fn print_help() {
    println!("{}", help_text());
}

/// The help text as one string, so a test can read what a user reads.
///
/// A plain literal rather than a `format!`: nothing is interpolated, and every brace in it
/// is meant literally (the JSON examples), which is why none of them is doubled.
fn help_text() -> String {
    String::from(
        "pet-harness — the Rust harness\n\n\
         USAGE:\n  \
         pet-harness serve --root <dir> [--profile <id>] [--workspace <dir>] [--workspace-id <id>] [--assistant-id <id>] [--connection-id <id>] [--memory on|off] [--stdio] \
         [--script <file> | --provider openai|anthropic|gemini|responses|replay --model <id> [--base-url <url>] \
         [--api-key-env <name>] [--auth-mode bearer|none] [--fixture <path>]] [--context-window <tokens>] [--max-output-tokens <tokens>] \
         [--model-config <file>] [--capabilities <json|@file>] [--max-tokens <n>] [--budget-tokens <n>] [--progress-repeat-warn <n,n,...>] [--progress-repeat-stop <n>] [--progress-stall-warn <n,n,...>] [--progress-stall-stop <n>] [--progress-failure-warn <n,n,...>] [--progress-failure-stop <n>] [--approval ask|allow|deny] [--exec-tier read-only|workspace|host-auto] [--allow-interpreters] [--process-memory-mib <n>] [--process-cpu-seconds <n>] [--test-tools] [--step-ceiling-hook] [--reasoning-effort none|minimal|low|medium|high|xhigh|max]\n  \
         pet-harness run --root <dir> --task <file.json> [same provider flags] [--fixture <path>] [--record <path>] [--budget-tokens <n>] [--progress-repeat-warn <n,n,...>] [--progress-repeat-stop <n>] [--progress-stall-warn <n,n,...>] [--progress-stall-stop <n>] [--progress-failure-warn <n,n,...>] [--progress-failure-stop <n>] [--verification <spec.json>] [--verify-timeout-ms <n>] [--approval ask|allow|deny] [--max-requests <n>] [--max-wall-clock-ms <n>] [--retention-events <n>] [--task-children 0..4] [--process-memory-mib <n>] [--process-cpu-seconds <n>] [--test-tools] [--step-ceiling-hook]\n  \
         pet-harness import --root <store> --bundle <dir> [--profile <id>] [--dry-run]\n  \
         pet-harness verify-artifacts --manifest <file.json>\n  \
         pet-harness verify-delivery --deliverable <dir> [--out <dir>] [--entry <file>] [--evidence-query <query>] [--browser-executable <path>] [--python <path>] [--timeout-ms <ms>] [--block-external]\n  \
         pet-harness doctor --root <dir>\n  \
         pet-harness reason-codes\n  \
         pet-harness version\n\n\
         `verify-artifacts` is what `verifySpec {mode: \"artifacts\"}` runs: it reads the\n\
         manifest the turn wrote (paths plus the digest observed after each write), checks\n\
         every file is still there and unchanged, parses .docx packages and text files, and\n\
         resolves every picture a .docx embeds to a media part inside it. It prints one JSON\n\
         report. It never opens the store, so it can run while the harness\n\
         that started it holds the single-writer lease. A pass covers landing and structure\n\
         only — no functional or content check is performed.\n\n\
         `verify-delivery` runs the bundled isolated-delivery probe: it copies the deliverable\n\
         (skipping node_modules, VCS and .dsh-delivery-evidence) to a clean root, serves that\n\
         copy over local HTTP and checks default-page state, image naturalWidth, failed\n\
         requests, interactions, multi-phase screenshots and subpath deployment in headless\n\
         Chromium via Python Playwright and Pillow (PET_PYTHON or --python selects the\n\
         interpreter; DELIVERY_PROBE_CHROMIUM or --browser-executable overrides Chromium).\n\
         It prints one JSON object and opens no store. It NEVER exits 0: exit 1 means probe\n\
         fail (fresh browser run with failed checks; blocker/major failures can support\n\
         substantive findings), exit 4 means probe ran with no blocker/major fail but\n\
         quality and unverified checks remain unverified, exit 3 means browser evidence\n\
         is unavailable or untrusted (missing browser/Playwright/Pillow, timeout, probe\n\
         error, unreadable/stale result or tree fingerprint mismatch) and exit 2 means\n\
         unusable arguments. qualityVerdict is always \"unverified\" — aesthetics, motion\n\
         direction and semantic fidelity stay with the reviewer.\n\n\
         A model's contextWindow is a fact: it is declared, never defaulted. The first source \
         that states it wins: --context-window, then the product model config (--model-config), \
         then the provider's own GET /models listing. A model none of them gives a window for is \
         refused, with all three sources named and no guessed number. The maxOutputTokens \
         ceiling is not required: a stated one (any of the same three sources, same order) is \
         used, otherwise it is derived as a conservative share of the window and reported as \
         derived. GET /models therefore runs whenever either number is still unstated — an \
         endpoint's own lower ceiling beats a derived one, and a stated number of yours beats \
         both.\n\n\
         --max-tokens is the caller's own ceiling for one answer; it narrows the declaration and \
         never stands in for it.\n\n\
         --workspace-id tells this process which registered workspace it is the assistant for: \
         it is the id a fact about \"this project\" is filed under and the only id this process \
         will read a workspace fact back from. Unstated (or empty) means no workspace was \
         registered, so a workspace-scoped memory write is refused with the reason rather than \
         filed under an id nobody named; the id is the host's own string and this build neither \
         derives nor rewrites it.\n\n\
         --memory states whether this launch reads what the assistant remembers into the model's\n\
         prompt. Unstated is `on`, which is what every launch before this flag did. `off` attaches\n\
         no memory source at all, so the system message carries no memory section — the same\n\
         shape as a deployment that serves no memory, not a section that says it was muted.\n\
         Short-term conversation history is not this switch: the turn's own history is read from\n\
         the store either way. The host's existing memory setting is what selects the value, so\n\
         the flag and the settings page cannot disagree about whether memory is on.\n\n\
         --auth-mode states how this launch's requests prove who they are. Unstated is `bearer`: \
         the key from --api-key-env travels as `Authorization: Bearer …`, which is what every \
         launch before this flag did, byte for byte. `--auth-mode none` is the local-engine \
         mode: no key is read (one sitting in the environment is not sent) and no credential \
         header is written - not for the model listing, not for the streamed request, and not \
         for the request that carries a tool result back. It is implemented for --provider \
         openai and --provider responses, because those are the wires such an engine serves \
         (Chat Completions and Responses); naming it on the other two protocols, or on a \
         scripted run, is refused rather than quietly dropped. The mode is never inferred from \
         an endpoint looking local: `127.0.0.1` is also where a key-checking proxy lives, so \
         this is a statement or it is the default. \
         The same field (`authMode`) is what a connection document carries, so the settings page \
         and this flag cannot say two different things; a save that flips the document's field \
         cannot change the header this launch already sends, which needs a restart.\n\n\
         --capabilities declares what the model can be asked to do beside its window: \
         {\"imageInput\": true|false|\"unknown\", \"toolCalling\": ..., \"thinking\": ..., \
         \"reasoningEfforts\": [\"low\", \"medium\", \"high\"]} (or @file). \
         Resolved like the window - command line, then the product model config's `capabilities` \
         block, then the provider's own listing - and each fact on its own. A fact nobody \
         declares stays unknown: images are then not sent (and the model is told so, with the \
         file's path), tools are still offered, and reasoning is still requested, because \
         withholding those would break every deployment that never declared anything. Declared \
         absent, they are withheld.\n\n\
         --reasoning-effort states how deep this run wants the model to think: none, minimal, \
         low, medium, high, xhigh or max (the vocabulary providers declare). It is an *intent*, \
         and the level only reaches the wire when two more things hold: the connection speaks \
         `reasoning_effort` (openai_chat) or `reasoning.effort` (openai_responses), and the model \
         declares that level in `reasoningEfforts` (from the provider's own `/models` declaration, \
         the catalog or the product's model config). A model that declared nothing is sent no such \
         field at all - an undeclared level is an upstream 4xx, not a deeper thought. Unstated, \
         every request is byte-for-byte what it was before this flag existed, and the endpoint \
         keeps its own default. `--reasoning-effort none` is the same wire value the per-request \
         downgrade writes (`reasoning_effort: \"none\"`), and it never needs a declaration. The \
         Messages and GenerateContent adapters have no such field: they say so on stderr and the \
         run continues.\n\n\
         --budget-tokens states an explicit whole-turn cumulative token ceiling, not a second \
         answer ceiling: it bounds what every request in the turn spends together rather than \
         the size of any one context. Unstated, there is no whole-turn token ceiling and none \
         is derived from --max-requests or the model's contextWindow; each single request is \
         still bounded by the model's declared contextWindow and output ceiling, and the turn \
         is bounded by the wall clock when stated and, when explicitly configured, the loop's \
         progress, repeat and failure shape ceilings. Stated, the ceiling is not clamped to the \
         window. --max-wall-clock-ms states the wall-clock ceiling; unstated, no wall-clock \
         ceiling is imposed.\n\n\
         --progress-repeat-warn / --progress-repeat-stop, --progress-stall-warn / \
         --progress-stall-stop and --progress-failure-warn / --progress-failure-stop configure \
         the warning-first shape ceilings. Warning flags take comma-separated strictly \
         increasing positive integers; stop flags take one positive integer strictly greater \
         than the last warning step. Unstated, the stop flags are disabled: the shape guard \
         warns only and never stops the turn on a fixed count. Warning defaults are repeat \
         3,5,8, stall 12,24 and failure 3,6,9. Invalid values are refused before the store is \
         opened.\n\n\
         --verify-timeout-ms sets the independent verification command deadline in milliseconds. \
         It must be between pet-loop's minimum and maximum; unstated, pet-loop's existing default applies.\n\n\
         --max-requests states an explicit hard ceiling on **work** requests. Unstated, there is \
         no request-count ceiling and a normal long turn may make hundreds of requests. When \
         stated, a turn that reaches the ceiling stops working, and is then allowed exactly one \
         further request with no tools attached, so the answer it already earned can reach the \
         user: a ceiling of N can therefore cost N+1 requests, and the turn's own record says \
         both numbers (`modelCalls` is the total, the budget code names the ceiling and the one \
         wrap-up). A model that ignores the ceiling does not get a third. An explicit token \
         ceiling above is not widened by that request.\n\n\
         The `serve` endpoint is one named pipe per profile (Unix: one socket). `--stdio` serves\n\
         the same protocol over this process's stdin/stdout.\n\n\
         A launch names its model backend: `--script <file>` for a recorded turn, or `--provider` \
         with `--model <id>` for a real endpoint. Naming neither is a refusal with a non-zero \
         exit - not a placeholder turn - because a process that accepts work and can never answer \
         anything looks alive and is not.\n\n\
         --provider replay turns a recorded fixture into a model backend with no socket: the \
         fixture answers the turn, and a request the fixture did not record is refused with the \
         typed `fixture_miss` and a non-zero exit instead of falling back to the network. \
         --fixture <path> names that recording and is required by `--provider replay`; a fixture \
         that records wire exchanges is decoded by the adapter's own codec, so the bytes are \
         read the same way a socket would read them. `run --record <path>` is the other half: it \
         wraps the live provider in the existing recorder for one turn and writes the fixture. \
         A recording covers every request the turn made, in order: a turn that dispatches a \
         tool and asks again is recorded as two requests, and the replay answers request n \
         with request n's recorded answer - never with a later one served early, and never by \
         falling back to the network. Recording and replaying turn off the per-request \
         `[environment]` tail, because its git state is a fact about this checkout and the \
         fixture has to name the turn, not the machine. Neither flag changes the redaction \
         rule: the recorder's own sanitizer writes the file.\n\n\
         --test-tools offers the test surface (`test.sleep`, `test.gate`) beside the production \n\
         tools. It exists so a test can hold a turn open and then cancel or kill it, or — for \n\
         `test.gate` — hold it until the test's own loopback endpoint says go; a production \n\
         turn never has either, and no environment variable turns them on — the flag on this \n\
         command line is the only switch.\n\n\
         --step-ceiling-hook registers the builtin step-ceiling guard on the loop's runtime \n\
         hook surface. The loop enforces that ceiling inline either way, so the turn's terminal \n\
         and events are the same with the flag on or off; it is the statement that decides \n\
         whether the guard reaches a turn through the hook point instead of only through the \n\
         inline check. Unstated, nothing is registered and the turn is byte-for-byte the one \n\
         before this surface existed.\n\n\
         `reason-codes` prints one JSON object: the terminal reason-code registry this build \n\
         writes, one array per terminal state. It opens no store and starts no model, so a \n\
         script can ask what this build accepts without running anything."
    )
}

/// The build's identity, printed as one JSON object.
///
/// The packaging stage compares this report with the manifest it writes next to the
/// shipped binary, so a stale or hand-copied executable cannot pass as the built one:
/// the manifest's `version`/`target` have to equal what the binary itself says.
fn version() -> Result<i32, String> {
    println!(
        "{}",
        serde_json::to_string_pretty(&json!({
            "name": env!("CARGO_PKG_NAME"),
            "version": env!("CARGO_PKG_VERSION"),
            "target": build_target(),
        }))
        .unwrap_or_else(|_| "{}".to_string())
    );
    Ok(0)
}

/// `<arch>-<os>` for the platform the binary was compiled for.
fn build_target() -> String {
    format!("{}-{}", std::env::consts::ARCH, std::env::consts::OS)
}

/// The terminal reason-code registry this build accepts, as one JSON object.
///
/// Every group is the kernel constant itself rather than a copy: a copy drifts in the
/// one direction that costs the most — the product maps a code this build never emits,
/// or the build emits one the product calls "unknown".
fn reason_code_registry() -> serde_json::Value {
    json!({
        "schema": "pet-harness.reason-codes/1",
        "terminals": {
            "completed": pet_kernel::event::REASON_CODES_COMPLETED,
            "delivered_unverified": pet_kernel::event::REASON_CODES_DELIVERED_UNVERIFIED,
            "failed": pet_kernel::event::REASON_CODES_FAILED,
            "cancelled": pet_kernel::event::REASON_CODES_CANCELLED,
            "budget": pet_kernel::event::REASON_CODES_BUDGET,
        },
    })
}

/// `reason-codes`: print [`reason_code_registry`] for a reader outside this process.
///
/// The product's UI mapping is checked against this output, so the answer has to come
/// from the built executable — a packaged install has no source tree to grep.
fn reason_codes() -> Result<i32, String> {
    let text = serde_json::to_string_pretty(&reason_code_registry())
        .map_err(|error| format!("reason-codes: {error}"))?;
    println!("{text}");
    Ok(0)
}

/// A limit the operator stated on the command line.
///
/// Strict on purpose: `--context-window abc`, `--context-window 0` and a negative
/// number used to be swallowed by `parse().ok().unwrap_or(512)`, which silently ran
/// the turn against a ceiling nobody chose.
pub(crate) fn command_line_limit(args: &Args, name: &str) -> Result<Option<u64>, String> {
    // The parser stores keys without the `--` prefix it strips; the message keeps the
    // spelling the operator typed.
    let flag = format!("--{name}");
    let Some(raw) = args.value(name) else {
        return Ok(None);
    };
    let parsed: u64 = raw
        .trim()
        .parse()
        .map_err(|_| format!("{flag} must be a positive integer, got {raw:?}"))?;
    if parsed == 0 {
        return Err(format!("{flag} must be at least 1, got {raw:?}"));
    }
    Ok(Some(parsed))
}

/// One comma-separated, strictly ascending list of positive threshold steps.
///
/// An empty list is refused by the flag parser only when the value is present-but-blank;
/// callers that want no warning step use the programmatic `ProgressLimits` value directly.
fn parse_progress_thresholds(raw: &str, flag: &str) -> Result<Vec<u64>, String> {
    if raw.trim().is_empty() {
        return Err(format!(
            "{flag} must be a comma-separated list of positive integers, got {raw:?}"
        ));
    }
    let mut values = Vec::new();
    for item in raw.split(',') {
        let item = item.trim();
        let value: u64 = item.parse().map_err(|_| {
            format!("{flag} must be a comma-separated list of positive integers, got {raw:?}")
        })?;
        if value == 0 {
            return Err(format!(
                "{flag} thresholds must be at least 1, got {value:?}"
            ));
        }
        if let Some(previous) = values.last().copied() {
            if value <= previous {
                return Err(format!(
                    "{flag} thresholds must be strictly increasing, got {previous} then {value} \
                     in {raw:?}"
                ));
            }
        }
        values.push(value);
    }
    Ok(values)
}

/// `0` is the disabled default, not an explicit flag value (the flag parser refuses an
/// explicit `0`), so only an enabled stop needs to sit above the warning steps.
fn validate_progress_stop(
    stop_flag: &str,
    stop: u64,
    warnings: &[u64],
    warn_flag: &str,
) -> Result<(), String> {
    if stop == 0 {
        return Ok(());
    }
    if let Some(last) = warnings.last().copied() {
        if stop <= last {
            return Err(format!(
                "{stop_flag} ({stop}) must be greater than the last warning threshold ({last}) \
                 from {warn_flag}"
            ));
        }
    }
    Ok(())
}

/// Applies the optional shape-ceiling flags onto the loop's defaults.
///
/// The product exposes no UI for these thresholds by default; a deployment can override them
/// through the launch arguments (`assistant_harness_args` in the product / deployment
/// configuration), which reach this CLI. Unstated flags leave [`pet_loop::progress::ProgressLimits::default`]
/// byte-for-byte in place.
fn apply_progress_thresholds(
    args: &Args,
    limits: &mut pet_loop::progress::ProgressLimits,
) -> Result<(), String> {
    let repeat_warn = match args.value("progress-repeat-warn") {
        Some(raw) => parse_progress_thresholds(&raw, "--progress-repeat-warn")?,
        None => limits.repeat_warning_thresholds.clone(),
    };
    let stall_warn = match args.value("progress-stall-warn") {
        Some(raw) => parse_progress_thresholds(&raw, "--progress-stall-warn")?,
        None => limits.stall_warning_thresholds.clone(),
    };
    let failure_warn = match args.value("progress-failure-warn") {
        Some(raw) => parse_progress_thresholds(&raw, "--progress-failure-warn")?,
        None => limits.failure_warning_thresholds.clone(),
    };
    let repeat_stop =
        command_line_limit(args, "progress-repeat-stop")?.unwrap_or(limits.max_repeats);
    let stall_stop =
        command_line_limit(args, "progress-stall-stop")?.unwrap_or(limits.max_stall_steps);
    let failure_stop = command_line_limit(args, "progress-failure-stop")?
        .unwrap_or(limits.max_consecutive_failures);
    validate_progress_stop(
        "--progress-repeat-stop",
        repeat_stop,
        &repeat_warn,
        "--progress-repeat-warn",
    )?;
    validate_progress_stop(
        "--progress-stall-stop",
        stall_stop,
        &stall_warn,
        "--progress-stall-warn",
    )?;
    validate_progress_stop(
        "--progress-failure-stop",
        failure_stop,
        &failure_warn,
        "--progress-failure-warn",
    )?;
    limits.repeat_warning_thresholds = repeat_warn;
    limits.max_repeats = repeat_stop;
    limits.stall_warning_thresholds = stall_warn;
    limits.max_stall_steps = stall_stop;
    limits.failure_warning_thresholds = failure_warn;
    limits.max_consecutive_failures = failure_stop;
    Ok(())
}

/// The ceilings a started process runs under, from the flags that declare them.
///
/// Two dimensions of the four the guide's §4.2 asks for ("超时上限及 CPU/内存/网络出口控制"):
/// memory and user CPU. Both are optional, and **nothing here invents a number** — a build
/// that declares neither runs under no ceiling, which is what `contracts/permission.md`
/// says this boundary is (a fence around what a call touches, not an OS sandbox).
///
/// The other two are stated rather than wired, because pretending otherwise is the defect
/// this ledger exists to stop: network egress needs a firewall rule or a kernel shim this
/// product does not ship, and a disk quota has no portable mechanism here.
fn configure_process_limits(args: &Args) -> Result<(), String> {
    let memory_mib = command_line_limit(args, "process-memory-mib")?;
    let cpu_seconds = command_line_limit(args, "process-cpu-seconds")?;
    if memory_mib.is_none() && cpu_seconds.is_none() {
        return Ok(());
    }
    pet_tools::process_limits::configure(pet_tools::process_limits::ProcessLimits {
        memory_bytes: memory_mib.map(|mib| mib.saturating_mul(1024 * 1024)),
        cpu_ms: cpu_seconds.map(|seconds| seconds.saturating_mul(1000)),
    })
    .map_err(|error| format!("--process-memory-mib/--process-cpu-seconds: {error}"))
}

/// The two limits the operator declared, when they declared both.
fn command_line_declaration(args: &Args) -> Result<pet_providers::DeclaredLimits, String> {
    // Partial on purpose (AUTO-MODEL Task A): the operator may state the window alone, and the
    // output ceiling is then derived by `pet_providers::resolve` — the same rule a role and an
    // execution snapshot use. Stating the ceiling alone is also accepted: the window may still
    // come from the product config or the endpoint's listing.
    Ok(pet_providers::DeclaredLimits {
        context_window: command_line_limit(args, "context-window")?,
        max_output_tokens: command_line_limit(args, "max-output-tokens")?,
    })
}

/// What an operator reads about this model's numbers, in one line.
///
/// The two facts are stated differently because they **are** different: the window is declared by
/// a source, while the ceiling is either declared or this build's own conservative share. Printing
/// "declared by …" for a derived number would be the same defect as asking the user to supply one.
fn limits_line(model: &str, resolved: &pet_providers::ResolvedLimits) -> String {
    let ceiling = match resolved.output {
        pet_providers::OutputResolution::Declared(source) => {
            format!(
                "maxOutputTokens {} (declared by {})",
                resolved.limits.max_output_tokens,
                source.name()
            )
        }
        pet_providers::OutputResolution::DerivedFromWindow => format!(
            "maxOutputTokens {} (derived from the window: no source stated one)",
            resolved.limits.max_output_tokens
        ),
    };
    format!(
        "{model}: contextWindow {} (declared by {}), {ceiling}",
        resolved.limits.context_window,
        resolved.source.name()
    )
}

/// The capability declaration the operator stated, when they stated one (D4.5-A9).
///
/// `--capabilities` takes either the JSON itself or `@<path>` to a file holding it (a shell
/// that mangles quotes is not a reason to mis-declare a model). Anything it cannot read
/// exactly is refused here, before a provider is built: a declaration the harness half
/// understands is worse than no declaration, because the operator believes it took effect.
fn capabilities_declaration(args: &Args) -> Result<pet_providers::DeclaredCapabilities, String> {
    let Some(raw) = args.value("capabilities") else {
        return Ok(pet_providers::DeclaredCapabilities::default());
    };
    let text = match raw.strip_prefix('@') {
        Some(path) => std::fs::read_to_string(path)
            .map_err(|error| format!("--capabilities @{path} cannot be read: {error}"))?,
        None => raw.to_string(),
    };
    pet_providers::DeclaredCapabilities::from_declaration_json(&text)
        .map_err(|error| format!("--capabilities {error}"))
}

/// The product's model config, when `--model-config` names one.
fn product_model_config(args: &Args) -> Result<Option<pet_providers::ProductModelConfig>, String> {
    let Some(path) = args.value("model-config") else {
        return Ok(None);
    };
    let text = std::fs::read_to_string(&path)
        .map_err(|error| format!("cannot read the model config {path}: {error}"))?;
    let config = pet_providers::ProductModelConfig::from_json(&text)
        .map_err(|error| format!("the model config {path} {error}"))?;
    Ok(Some(config))
}

/// The reasoning level this run asks for (`--reasoning-effort`), if it asked for one.
///
/// Strict on purpose: a misspelled level is a refusal here, not a silent "no opinion". The one
/// failure this parameter must not have is the quiet one — the operator believes the model
/// thinks harder while the request on the wire is byte-for-byte what it was before.
///
/// The flag states **intent only**. Whether a level is reachable at all is decided further in:
/// by the protocol (only the two OpenAI-dialect adapters spell these), and by the model's own
/// `reasoningEfforts` declaration, without which no level is ever sent.
fn reasoning_effort(args: &Args) -> Result<pet_providers::ReasoningEffort, String> {
    let Some(raw) = args.value("reasoning-effort") else {
        return Ok(pet_providers::ReasoningEffort::Unspecified);
    };
    pet_providers::ReasoningEffort::parse(&raw).ok_or_else(|| {
        format!(
            "--reasoning-effort {raw:?} is not a level; use none, minimal, low, medium, high, \
             xhigh or max (leave the flag out to say nothing and let the endpoint keep its own \
             default)"
        )
    })
}

/// One honest line for a protocol that has no field for a level.
///
/// Not a refusal: the run is otherwise correct, and a product that always passes the flag for
/// every model must not fail on its Messages or GenerateContent models because of it. Not silent
/// either — the supervisor keeps stderr, so the operator can see that the level went nowhere.
fn note_effort_not_sent(protocol: &str, effort: pet_providers::ReasoningEffort) {
    if effort == pet_providers::ReasoningEffort::Unspecified {
        return;
    }
    eprintln!(
        "pet-harness: --reasoning-effort {} is not sent: the {protocol} adapter has no \
         reasoning-effort field (only openai_chat and openai_responses do)",
        effort.as_str()
    );
}

/// `--memory on|off`: whether this launch reads what the assistant remembers.
///
/// Unstated is `on`, which is what every launch before the flag existed did. `off` attaches
/// no memory source at all, so the system message carries no memory section — the same shape
/// as a deployment that serves no memory. Short-term conversation history is not this switch:
/// it is read from the store per turn either way.
///
/// Strict, like the other launch facts: an unknown spelling is refused instead of being
/// rounded to a default, and a bare `--memory` (no value) is refused because `clap_lite`
/// records it as a flag and silently treating it as `on` would ignore a statement the
/// caller meant to make.
fn memory_switch(args: &Args) -> Result<bool, String> {
    let Some(raw) = args.value("memory") else {
        if args.flag("memory") {
            return Err(
                "--memory needs a value: on|off (leave the flag out for `on`, the default)"
                    .to_string(),
            );
        }
        return Ok(true);
    };
    match raw.trim().to_ascii_lowercase().as_str() {
        "on" => Ok(true),
        "off" => Ok(false),
        other => Err(format!(
            "--memory {other:?} is not a setting this build knows; use on|off (leave the flag \
             out for `on`, the default)"
        )),
    }
}

/// `--auth-mode bearer|none`: how this launch's requests prove who they are.
///
/// Unstated is `bearer`, which is what every launch before the flag existed did, byte for byte.
/// `none` is the local-engine mode: no key is read and no credential header is written — for the
/// model listing and for every streamed request alike, so a model round trip that calls a tool
/// and sends its result back carries no header either.
///
/// Strict, like every other flag here: a spelling nobody knows is refused instead of being
/// rounded to the default. `--auth-mode nnoe` read as `bearer` would send the credential the
/// operator just said not to send, and the launch would look like it obeyed.
///
/// The flag **with no value** is the same refusal: `clap_lite` cannot tell `--auth-mode` at
/// the end of argv (or right before another `--flag`) from "not given at all" — it records it
/// as a bare flag — so answering `bearer` there would silently round a stated flag to the
/// default, which is exactly the defect the strict parse exists to prevent.
fn auth_mode(args: &Args) -> Result<pet_providers::AuthMode, String> {
    let Some(raw) = args.value("auth-mode") else {
        if args.flag("auth-mode") {
            return Err(format!(
                "--auth-mode needs a value: {} (leave the flag out for `bearer`, the default)",
                pet_providers::AuthMode::spellings()
            ));
        }
        return Ok(pet_providers::AuthMode::Bearer);
    };
    pet_providers::AuthMode::parse(&raw).ok_or_else(|| {
        format!(
            "--auth-mode {raw:?} is not a mode this build knows; use {} (leave the flag out for \
             `bearer`, the default)",
            pet_providers::AuthMode::spellings()
        )
    })
}

/// Where one protocol lives on the command line, for a refusal to name the launch to fix.
fn launch_spelling(protocol: &str) -> String {
    match protocol {
        "openai_chat" => "--provider openai".to_string(),
        "anthropic_messages" => "--provider anthropic".to_string(),
        "gemini_generate_content" => "--provider gemini".to_string(),
        "openai_responses" => "--provider responses".to_string(),
        // No `--provider` at all: this launch is the scripted one (or it is refused further
        // down for naming no backend either).
        "" => "--script".to_string(),
        other => format!("--provider {other}"),
    }
}

/// Refuses `--auth-mode none` where nothing could honour it, before a provider is built.
///
/// The judgement is [`pet_providers::AuthMode::honoured_by`] — the same call the save-time
/// validator and the provider factory make — so the three seams cannot disagree about which
/// wire has the switch. Naming `none` on the others would be a flag this launch quietly drops,
/// which is the dead-knob shape this build refuses; the refusal is the honest answer, and it
/// names the one launch that does work.
fn refuse_auth_none_elsewhere(
    mode: pet_providers::AuthMode,
    protocol: Option<&'static str>,
) -> Result<(), String> {
    let protocol = protocol.unwrap_or("");
    if mode.honoured_by(protocol) {
        return Ok(());
    }
    Err(format!(
        "--auth-mode {} cannot be honoured by {}: a local engine that authenticates \
         nothing is reached through --provider openai or --provider responses with --base-url \
         naming it (those adapters speak the wires such an engine serves: {}). Every other \
         protocol sends its own credential header, and a scripted turn sends no request at all",
        mode.as_str(),
        launch_spelling(protocol),
        pet_providers::NONE_AUTH_PROTOCOLS.join(", ")
    ))
}

fn verifier_timeout_ms(args: &Args) -> Result<Option<u64>, String> {
    let Some(raw) = args.value("verify-timeout-ms") else {
        return Ok(None);
    };
    let timeout_ms: u64 = raw.parse().map_err(|_| {
        format!(
            "--verify-timeout-ms must be an integer in the pet-loop verifier range, got {raw:?}"
        )
    })?;
    if !(pet_loop::MIN_VERIFIER_TIMEOUT_MS..=pet_loop::MAX_VERIFIER_TIMEOUT_MS)
        .contains(&timeout_ms)
    {
        return Err(format!(
            "--verify-timeout-ms must be in {}..={} milliseconds (inclusive), got {timeout_ms}",
            pet_loop::MIN_VERIFIER_TIMEOUT_MS,
            pet_loop::MAX_VERIFIER_TIMEOUT_MS
        ));
    }
    Ok(Some(timeout_ms))
}

/// The host product's tool declaration, as this process received it.
///
/// [`pet_tools::HOST_TOOLS_ENV`] is the one channel the host's backends arrive through
/// (B10/B11), and this is its **only** read: `serve`/`run`/`acp` (through [`build_config`]),
/// `skills` and `mcp` all answer from here, so no two subcommands can describe the same launch
/// differently. Absent text is the default deployment, byte-identical to before the variable
/// existed; text this build cannot read is returned unchanged so `HostTools::parse` — still the
/// one reader — reports it and takes nothing from it.
fn host_declaration() -> Option<String> {
    let text = std::env::var(pet_tools::HOST_TOOLS_ENV).ok();
    launch_declaration(text.as_deref())
}

/// The declaration every command answers from: the host's text plus this build's own document
/// worker (W14-D3).
///
/// An argument rather than a read, so the single read above stays one line and the merging rule
/// is testable without touching the environment. The merging itself lives once, in
/// `document_worker::declare_self`: absent or blank text still declares the self worker (that is
/// what a deployment with no product host needs), and unreadable text comes back **unchanged**
/// rather than replaced by a declaration this build invented.
fn launch_declaration(env_text: Option<&str>) -> Option<String> {
    pet_harness::document_worker::declare_self(env_text)
}

/// What the host product said about its three switches, as the launch delivered it.
///
/// Three states, because the read has three: the variable was absent, it carried text, or it
/// carried bytes that are not UTF-8. The last one cannot travel as `&str`, so it is named here
/// instead of being folded into "nothing was declared" — which would reopen every switch the
/// user closed.
enum LaunchSwitches {
    Absent,
    Text(String),
    Unreadable,
}

/// The one read of `pet_permission::DISABLED_CAPABILITIES_ENV` in this binary (audit A7).
fn launch_switches() -> LaunchSwitches {
    match std::env::var(pet_permission::DISABLED_CAPABILITIES_ENV) {
        Ok(text) => LaunchSwitches::Text(text),
        Err(std::env::VarError::NotPresent) => LaunchSwitches::Absent,
        Err(std::env::VarError::NotUnicode(_)) => LaunchSwitches::Unreadable,
    }
}

/// The launch's policy: the shipped defaults, narrowed by whatever the product stated.
fn launch_config(root: PathBuf, workspace: PathBuf) -> HarnessConfig {
    match launch_switches() {
        LaunchSwitches::Absent => HarnessConfig::new(root, workspace),
        LaunchSwitches::Text(text) => {
            HarnessConfig::new_with_declaration(root, workspace, Some(text.as_str()))
        }
        // Not text, so not a declaration this build may act on: fail closed, exactly as an
        // unparseable one does.
        LaunchSwitches::Unreadable => {
            let mut config = HarnessConfig::new(root, workspace);
            config
                .policy
                .refuse_declaration("the declaration is not valid UTF-8");
            config
        }
    }
}

fn build_config(args: &Args) -> Result<HarnessConfig, String> {
    let root = args
        .value("root")
        .ok_or_else(|| "--root is required".to_string())?;
    let root = PathBuf::from(root);
    let workspace = args
        .value("workspace")
        .map(PathBuf::from)
        .unwrap_or_else(|| root.join("workspace"));
    std::fs::create_dir_all(&workspace)
        .map_err(|error| format!("cannot create the workspace: {error}"))?;
    let mut config = launch_config(root, workspace);
    if let Some(profile) = args.value("profile") {
        if !pet_kernel::is_namespaced_id(&profile) {
            return Err(format!(
                "--profile must be a namespaced id like profile:local, got {profile:?}"
            ));
        }
        config.profile_id = profile;
    }
    // Which workspace this process is the assistant for (N06). Without it a workspace-scoped
    // memory fact has nowhere to live and the proposal is refused (`Refused{scope_not_owned}`
    // in `HarnessMemoryPropose`), which is the honest answer rather than filing the fact under
    // an id this process never owned. Unstated — including the empty string — leaves the field
    // empty, exactly as before this flag existed. The value is the host's own identity string
    // and is deliberately not validated here: `--profile` is checked because the endpoint name
    // is derived from it, while this id is only ever compared and stored, and a scheme this
    // build invented would refuse the registration table the product has not built yet.
    if let Some(workspace_id) = args.value("workspace-id") {
        config.workspace_id = workspace_id;
    }
    config.persona_id = args
        .value("assistant-id")
        .filter(|id| !id.trim().is_empty());
    // Whether this launch reads what the assistant remembers. Unstated is `on`, so every
    // connection saved before this flag existed behaves exactly as it did; `off` attaches no
    // memory source and leaves the system message without a memory section. The switch is a
    // launch fact because the host's own setting governs the whole process, and a value this
    // build does not know is refused rather than rounded to either side.
    config.memory_enabled = memory_switch(args)?;
    config.connection_id = args.value("connection-id").filter(|id| !id.is_empty());
    // How this process's requests authenticate, frozen here for `runtime.describe` — the same
    // function `provider_and_target` calls for the wire, so the reported mode and the sent
    // header cannot disagree. The flag's syntax is checked on **every** launch that builds a
    // config, so a valueless or misspelled `--auth-mode` is refused rather than quietly
    // ignored by a command that would not have used it.
    //
    // A launch with no `--provider` assembles no provider at all (`--script`), and stating a
    // mode for it would make the panel compare a header nobody sends: `None` is that launch's
    // honest answer.
    let launcher_auth = auth_mode(args)?;
    config.auth_mode = args
        .value("provider")
        .as_deref()
        .and_then(provider_protocol)
        .map(|_| launcher_auth);
    config.instance_epoch = pet_kernel::time::now_epoch_millis().max(1) as u64;
    // The operator's own statement about what may run here: `--exec-tier` is the visible
    // form, `--allow-interpreters` the older spelling of the same grant. Both land in one
    // field through one method, and a contradictory pair is refused rather than resolved —
    // two spellings, one judgment (`evidence/45/H0-FIX-W9-EXEC-TIER`).
    //
    // Without a tier an unattended turn cannot run a single interpreter (the ask has
    // nobody to answer it), and a stated workspace tier answers *only* that ask:
    // sensitive-path, credential and private-network questions keep failing closed
    // (`evidence/45/D1-REAL-2026-11-13.md` §3b).
    let exec_tier = match args.value("exec-tier") {
        None => None,
        Some(raw) => Some(pet_permission::ExecTier::parse(&raw).ok_or_else(|| {
            format!(
                "--exec-tier {raw} is not an execution tier this build knows; use one of \
                 read-only, workspace, host-auto"
            )
        })?),
    };
    config
        .policy
        .declare_exec_tier(exec_tier, args.flag("allow-interpreters"))?;
    // The operator's explicit ask for the test surface (`test.sleep`, `test.gate`).
    // `pet-tools` keeps those probes out of the production registry (H0-B14/F15), so a test
    // that spawns this binary has to name it on the command line; an environment variable
    // would let it appear in a production process with nothing to show for it.
    config.test_tools = args.flag("test-tools");
    // The loop-side extension surface, made reachable from a launch: the builtin
    // `StepCeilingGuard` is registered as a runtime hook when this flag is stated. It is a
    // launch statement for the same reason `--test-tools` is, and unstated it installs
    // nothing, so a process that does not name it behaves exactly as before.
    config.step_ceiling_hook = args.flag("step-ceiling-hook");
    // The host product's capability declaration (B10/B11) is one environment variable read
    // once, in `host_declaration`, so every later construction of the tool table — and the
    // sibling `skills` and `mcp` commands — see the same text. Absent = nothing declared = the
    // default deployment, byte-identical to before this existed; unreadable = no search tool
    // and a reason, never a tool that fails on every call. The self-declared document worker
    // (W14-D3) is appended in the same place: this binary is its own document backend
    // (`document-worker --stdio`), which is what makes a long parse killable on a deployment
    // with no product host; the host's own worker, when there is one, stays first because it
    // can do more.
    config.host_tools = host_declaration();
    // The model is a property of the turn, not only of the adapter: the request
    // body names it. Leaving this unset is what made every real request claim
    // `test-model` while the flag was silently ignored.
    if let Some(model) = args.value("model") {
        config.loop_config.model_id = model;
    }
    if let Some(provider_id) = args.value("provider") {
        // `replay` is a backend, not a wire: the fixture is the provider. It is not in
        // `SUPPORTED_PROTOCOLS` (that list is what a real connection may save), so it is
        // stated here before the protocol lookup can refuse it as an unknown provider.
        if provider_id == "replay" {
            config.protocol = "replay".to_string();
            if args.value("fixture").is_none() {
                return Err(
                    "--provider replay needs --fixture <path>: there is no live endpoint behind \
                     it to ask"
                        .to_string(),
                );
            }
            if args.value("record").is_some() {
                return Err(
                    "--record writes a live turn and --provider replay answers from a fixture; \
                     one launch cannot be both"
                        .to_string(),
                );
            }
        } else {
            // One flag, one protocol: `--provider` is *which wire this process speaks*, so the
            // snapshot `runtime.describe` reports is the same fact the adapter encodes. A
            // deployment that passes nothing keeps the first protocol, byte for byte. The value
            // may be the short spelling or the protocol id the panel stores (`provider_protocol`).
            match provider_protocol(&provider_id) {
                Some(protocol) => config.protocol = protocol.to_string(),
                None => {
                    return Err(format!(
                        "--provider {provider_id} is not a provider this build knows; use \
                         `openai` for any OpenAI-compatible endpoint, `anthropic` for the \
                         Messages protocol, `gemini` for GenerateContent, `responses` for the \
                         Responses protocol, `replay` for a recorded fixture (with `--fixture`), \
                         or `--script <file>` for the scripted one"
                    ))
                }
            }
            if args.value("fixture").is_some() {
                let spelling = launch_spelling(provider_protocol(&provider_id).unwrap_or_default());
                return Err(format!(
                    "--fixture belongs to `--provider replay`; {spelling} does not read a fixture"
                ));
            }
        }
    } else if args.value("fixture").is_some() {
        return Err("--fixture needs --provider replay".to_string());
    }
    // The caller's own ceiling for one answer. It narrows the model's declaration
    // instead of standing in for it; the declaration itself comes from
    // `--context-window`/`--max-output-tokens`, the product model config or the
    // provider's own metadata (see `provider_from_args`).
    config.loop_config.max_output_tokens = command_line_limit(args, "max-tokens")?;
    // Validated here as well, so a self-contradicting declaration is refused before the store
    // is opened rather than at the first request. Only the window can contradict a ceiling: a
    // statement that gives one number and not the other is a normal declaration now
    // (AUTO-MODEL Task A), and the missing ceiling is derived by `pet_providers::resolve`.
    let declared = command_line_declaration(args)?;
    // The ceilings every started process runs under, configured before any tool can spawn
    // one. Set-once on purpose: two answers to "how much may a child take" is a startup
    // bug, and this is the moment the operator's answer arrives.
    configure_process_limits(args)?;
    if let (Some(window), Some(cap)) = (
        declared.context_window,
        config.loop_config.max_output_tokens,
    ) {
        if cap > window {
            return Err(format!(
                "--max-tokens {cap} is larger than --context-window {window}: one answer is part \
                 of the same window"
            ));
        }
    }
    // The whole-turn token gate exists only when the caller states one. Unstated means no
    // cumulative token ceiling: it is not derived from the request count or the model's
    // window. Stated, the number is not clamped to the window.
    config.loop_config.budget.max_tokens = command_line_limit(args, "budget-tokens")?;
    // Warning-first shape ceilings are configurable per launch (positive integers, strictly
    // increasing warning steps, stop strictly above the last warning). Unstated keeps the
    // defaults.
    apply_progress_thresholds(args, &mut config.loop_config.progress)?;
    // Optional explicit request ceiling. Default is none: a normal long turn is not
    // bounded by a fixed request count.
    // Subtasks (D6): how many children one turn may run at once. `0` is the honest off switch —
    // task tools leave model requests; the runtime snapshot explains why with HG-U-TASKS.
    if let Some(children) = args.value("task-children") {
        let parsed: usize = children
            .parse()
            .map_err(|_| format!("--task-children must be a whole number, got {children:?}"))?;
        if parsed > pet_harness::tasks::MAX_PARALLEL_CHILDREN {
            return Err(format!(
                "--task-children accepts 0..={} (0 switches subtasks off); {parsed} would be a fan-out nobody bounded",
                pet_harness::tasks::MAX_PARALLEL_CHILDREN
            ));
        }
        config.task_children = parsed;
    }
    config.loop_config.turn_checkpoints = args.flag("turn-checkpoints");
    config.loop_config.resource_budget = args.flag("resource-budget");
    // A fixture is a statement about the turn, not about this checkout. The environment
    // tail names the branch, the last commit and the dirty counts — facts that change the
    // request digest on every commit — so a launch that records or replays leaves it out.
    // The workspace path itself is normalized by the digest (see
    // `ReplayFixture::request_digest_with_workspace`), so the remaining request is portable.
    if args.value("record").is_some() || args.value("provider").as_deref() == Some("replay") {
        config.loop_config.environment_tail = false;
    }
    if let Some(requests) = args.value("max-requests") {
        let parsed: u64 = requests
            .parse()
            .map_err(|_| format!("--max-requests must be a positive integer, got {requests:?}"))?;
        if parsed == 0 {
            return Err("--max-requests must be at least 1".to_string());
        }
        config.loop_config.budget.max_model_requests = Some(parsed);
        config.loop_config.request_limit_explicit = true;
    }
    // The wall clock is the third budget dimension, and it had no way to be stated: a run
    // could only ever use the 30-minute default, which made the dimension impossible to
    // exercise against a real endpoint (D4.5-A4). Stated, it replaces the default; it is
    // not derived from anything else and is not clamped.
    if let Some(milliseconds) = args.value("max-wall-clock-ms") {
        let parsed: u64 = milliseconds.parse().map_err(|_| {
            format!("--max-wall-clock-ms must be a positive integer, got {milliseconds:?}")
        })?;
        if parsed == 0 {
            return Err("--max-wall-clock-ms must be at least 1".to_string());
        }
        config.loop_config.budget.max_wall_clock_ms = parsed;
        config.loop_config.wall_clock_explicit = true;
    }
    // Retention is the one limit with a disk cost, so a run that wants to observe it has
    // to be able to state it: `hello` advertises `retentionEvents`/`retentionSeconds` and
    // the store enforces them, but before this flag a service could only ever use the
    // default 100 000 events (D4.5-A7).
    if let Some(events) = args.value("retention-events") {
        let parsed: u64 = events.parse().map_err(|_| {
            format!("--retention-events must be a positive integer, got {events:?}")
        })?;
        if parsed == 0 {
            return Err("--retention-events must be at least 1".to_string());
        }
        config.limits.retention_events = parsed;
    }
    if args.flag("test-tools") {
        if let Some(seconds) = args.value("test-retention-seconds") {
            config.limits.retention_seconds = seconds
                .parse::<u64>()
                .ok()
                .filter(|n| *n > 0)
                .ok_or("--test-retention-seconds needs a positive integer")?;
        }
    }
    Ok(config)
}

/// The connection one launch dialled, as one value.
///
/// These six facts are decided together — which connection the loop books, which protocol
/// speaks, at which URL, for which model, reading which key variable, under which auth mode —
/// and all four protocol branches resolve them in the same order. Handing them over as one
/// value is what keeps the branch that fills them in from having to agree on an argument
/// *order* with the one that builds the target; it is also what makes a forgotten fact a
/// compile error instead of a silently defaulted one.
struct LaunchConnection {
    /// The id this launch books; empty when the launch names none.
    connection_id: String,
    /// A wire protocol id (see [`provider_protocol`]), always one of this build's literals.
    protocol: &'static str,
    base_url: String,
    model: String,
    api_key_env: String,
    auth_mode: pet_providers::AuthMode,
}

/// Turns what this launch resolved into the factory's input.
///
/// The **inference** above each call (protocol defaults, discovery, which declaration source
/// wins) is a launch decision and stays here; the **construction** is the factory's, shared with
/// the child path so the two cannot drift into two ideas of what an adapter is.
fn target_for(
    connection: LaunchConnection,
    limits: pet_kernel::ports::ModelLimits,
    capabilities: pet_kernel::ports::ModelCapabilities,
) -> pet_harness::provider_factory::ModelTarget {
    let LaunchConnection {
        connection_id,
        protocol,
        base_url,
        model,
        api_key_env,
        auth_mode,
    } = connection;
    // The endpoint is normalized **here**, where the launch resolved which URL this process
    // talks to, and carried beside it: the loop books the identity and must not parse a URL of
    // its own (CACHE review P2-1 `endpoint-identity-gap`).
    let endpoint = pet_harness::provider_factory::endpoint_identity(&base_url);
    pet_harness::provider_factory::ModelTarget {
        connection_id,
        model_id: model,
        protocol: protocol.to_string(),
        endpoint: endpoint.endpoint,
        endpoint_digest: endpoint.endpoint_digest,
        base_url,
        api_key_env,
        // 认证方式是**这一次启动**从命令行拿到的一句话（`--auth-mode`），没有就是 `bearer`。
        // 它由 `LaunchConnection` 显式带着而不取默认值：少写一个字段就是"说了 none 却照发
        // 凭据"，而那必须编译不过，不能悄悄退回默认。
        auth_mode,
        limits,
        capabilities,
        // 由调用点按协议补（`with_reasoning`）：这里只有窗口与能力，它们对四种协议是同一件事。
        reasoning_effort: pet_providers::ReasoningEffort::Unspecified,
        declared_reasoning_efforts: pet_providers::ReasoningEfforts::NONE,
    }
}

/// Which protocol a `--provider` value names.
///
/// **Two spellings, one vocabulary.** The short names are what a person types at a shell;
/// the protocol id is what the panel stores (`SUPPORTED_PROTOCOLS`, the same list the panel
/// offers). Accepting the id here is what keeps the product from needing a protocol→flag
/// table of its own: a launch can pass the value it read out of the configuration service,
/// and a protocol added to the list is launchable without a second edit. A protocol the
/// build cannot encode still names nothing.
fn provider_protocol(value: &str) -> Option<&'static str> {
    match value {
        "openai" => Some("openai_chat"),
        "anthropic" => Some("anthropic_messages"),
        "gemini" => Some("gemini_generate_content"),
        "responses" => Some("openai_responses"),
        other => pet_harness::config_service::SUPPORTED_PROTOCOLS
            .iter()
            .copied()
            .find(|protocol| *protocol == other),
    }
}

/// Builds the provider the run will use, with the model's declared limits.
///
/// `--provider openai` is the real OpenAI-compatible streaming adapter. Its API key
/// is read from an environment variable at construction time and never printed,
/// logged or written anywhere; if the variable is missing the command fails with
/// the *name* of the variable and no network call is attempted.
///
/// The limits come from the first source that declares them — the command line, the
/// product model config, then the provider's own metadata — and a model none of them
/// declares is a refusal, not a default (see [`pet_providers::resolve`]).
/// The provider alone, for the tests in this file: the launch paths all keep the target too, so
/// the identity they book is the resolution they dialled.
#[cfg(test)]
async fn provider_from_args(
    args: &Args,
    product_config: Option<pet_providers::ProductModelConfig>,
) -> Result<Arc<dyn pet_kernel::Provider>, String> {
    provider_and_target(args, product_config)
        .await
        .map(|(provider, _target)| provider)
}

/// The same resolution, keeping the target it built the adapter from.
///
/// One resolution, two readers: the adapter needs the URL and the key, and the loop's cache
/// identity needs the connection and the **normalized** endpoint of the very same target. A
/// caller that resolved twice could book an identity for an endpoint it is not dialling.
/// The workspace root this launch will state, spelled the way the harness prompt spells it.
///
/// `build_config` has already created the directory by the time a provider is built, so
/// `display_path` resolves it to the same canonical text the system prompt carries. Record
/// and replay both digest requests with this text normalized, so the fixture does not name
/// the checkout it was taken in.
fn workspace_root_for(args: &Args) -> String {
    let root = args.value("root").map(PathBuf::from).unwrap_or_default();
    let workspace = args
        .value("workspace")
        .map(PathBuf::from)
        .unwrap_or_else(|| root.join("workspace"));
    pet_kernel::paths::display_path(&workspace)
}

async fn provider_and_target(
    args: &Args,
    product_config: Option<pet_providers::ProductModelConfig>,
) -> Result<
    (
        Arc<dyn pet_kernel::Provider>,
        pet_harness::provider_factory::ModelTarget,
    ),
    String,
> {
    // A fixture is its own backend: it has no URL, no key and no discovery step, so it is
    // resolved before anything below can ask a wire for facts. The `--base-url` this launch
    // may carry is deliberately not read — that is what makes "replay with the endpoint
    // unreachable" a proof rather than a claim.
    if args.value("provider").as_deref() == Some("replay") {
        return replay_entry::replay_provider_and_target(
            args,
            product_config,
            &workspace_root_for(args),
        );
    }
    let command_line = command_line_declaration(args)?;
    // 档位是这一次运行的意图，只有讲 `reasoning_effort`/`reasoning.effort` 的两种协议接它；
    // 其余协议拿到的是一句 stderr 实话，而不是一个凭空多出来的请求字段。
    let effort = reasoning_effort(args)?;
    // 认证方式同样是这一次启动的一句话（`--auth-mode`），没有就是 `bearer`（与之前逐字节
    // 相同）。先读、先拒绝：一条本版接不住的 `none` 不该走到"先去要一把 key"那一步，否则
    // 用户看到的是"缺 key"，而真正的原因是这条线没有那个开关。
    let auth = auth_mode(args)?;
    let protocol = args
        .value("provider")
        .as_deref()
        .and_then(provider_protocol);
    refuse_auth_none_elsewhere(auth, protocol)?;
    if protocol == Some("openai_chat") {
        let base_url = args
            .value("base-url")
            .unwrap_or_else(|| "https://api.openai.com/v1".to_string());
        let model = args
            .value("model")
            .ok_or_else(|| "--provider openai needs --model".to_string())?;
        let api_key_env = args
            .value("api-key-env")
            .unwrap_or_else(|| "OPENAI_API_KEY".to_string());
        // The mode decides whether a key is even looked for. `none` reads **nothing** from the
        // environment: a credential sitting there must not travel to an endpoint the connection
        // said wants none, and a launch that turned the variable into a refusal would be
        // demanding a key for a mode that exists precisely because there is none.
        let api_key = match auth {
            pet_providers::AuthMode::None => String::new(),
            pet_providers::AuthMode::Bearer => std::env::var(&api_key_env)
                .ok()
                .filter(|key| !key.trim().is_empty())
                .ok_or_else(|| {
                    format!(
                        "--provider openai needs an API key in the {api_key_env} environment \
                         variable (pass --auth-mode none for a local engine that authenticates \
                         nothing)"
                    )
                })?,
        };
        let product = product_config
            .as_ref()
            .map(|config| config.declaration(&model))
            .unwrap_or_default();
        let product_capabilities = product_config
            .as_ref()
            .map(|config| config.capability_declaration(&model))
            .unwrap_or_default();
        // One request answers up to three facts — the endpoint's own window, its own ceiling
        // and its declared capabilities — so it is made whenever **any** of the two limits is
        // still unstated, not only when the window is.
        //
        // The case that used to be missed: the operator states the window and not the ceiling,
        // and the endpoint would have told us a ceiling *lower* than the one this build derives
        // (OpenRouter's `top_provider.max_completion_tokens`, Gemini's `outputTokenLimit`). A
        // derived ceiling is a conservative guess; a stated one is the model's own fact. So the
        // request is made, and `resolve` still gives each fact to the first source that states
        // it — the endpoint is last, so it can only ever fill a gap, never override a stated
        // value.
        let stated_window = command_line.context_window.or(product.context_window);
        let stated_output = command_line.max_output_tokens.or(product.max_output_tokens);
        let discovered = if stated_window.is_none() || stated_output.is_none() {
            // The listing authenticates exactly as the streaming request does — one
            // `Credential`, one `authorize` — so a `none` connection's `/models` carries no
            // header either. A listing sent with a key the run said not to send is the same
            // secret going somewhere else.
            let credential = pet_providers::Credential::for_mode(auth, &api_key);
            pet_providers::openai::discover_model(&base_url, &model, credential, 15_000).await
        } else {
            (
                pet_providers::DeclaredLimits::default(),
                pet_providers::DeclaredCapabilities::default(),
            )
        };
        let provider_limits = discovered.0;
        let provider_capabilities = discovered.1;
        let resolved = pet_providers::resolve(
            &model,
            pet_providers::Declarations {
                command_line,
                product,
                provider: provider_limits,
            },
        )
        .map_err(|error| error.to_string())?;
        let capabilities = pet_providers::resolve_capabilities(
            resolved.limits,
            capabilities_declaration(args)?,
            product_capabilities,
            provider_capabilities,
        );
        // Visible on stderr (which the product's supervisor keeps): an operator can
        // see which source won and with which numbers, instead of inferring it.
        eprintln!("pet-harness: model {}", limits_line(&model, &resolved));
        // Silence for the default: the `bearer` launch prints exactly what it printed before
        // this flag existed. Stated only when it is the surprising mode, so the line that says
        // "no credential header is sent" cannot be missing from a run that does not send one.
        if auth == pet_providers::AuthMode::None {
            eprintln!(
                "pet-harness: auth none: no API key is read and no Authorization header is sent \
                 to {base_url}"
            );
        }
        eprintln!(
            "pet-harness: model {model}: capabilities {}",
            capabilities.capabilities().describe()
        );
        for line in capabilities.diagnostics() {
            eprintln!("pet-harness: {line}");
        }
        let target = target_for(
            LaunchConnection {
                connection_id: args.value("connection-id").unwrap_or_default(),
                protocol: "openai_chat",
                base_url,
                model,
                api_key_env,
                auth_mode: auth,
            },
            resolved.limits,
            capabilities.capabilities(),
        )
        // 档位与它的声明：只有 openai_chat 读得到 `reasoning_effort` 这个字段。
        .with_reasoning(effort, capabilities.reasoning_efforts);
        return pet_harness::provider_factory::provider_for(&target)
            .map(|provider| (provider, target))
            .map_err(|error| error.to_string());
    }
    if protocol == Some("anthropic_messages") {
        let base_url = args
            .value("base-url")
            .unwrap_or_else(|| "https://api.anthropic.com/v1".to_string());
        let model = args
            .value("model")
            .ok_or_else(|| "--provider anthropic needs --model".to_string())?;
        let api_key_env = args
            .value("api-key-env")
            .unwrap_or_else(|| "ANTHROPIC_API_KEY".to_string());
        if std::env::var(&api_key_env)
            .ok()
            .filter(|key| !key.trim().is_empty())
            .is_none()
        {
            return Err(format!(
                "--provider anthropic needs an API key in the {api_key_env} environment \
                 variable"
            ));
        }
        let product = product_config
            .as_ref()
            .map(|config| config.declaration(&model))
            .unwrap_or_default();
        let product_capabilities = product_config
            .as_ref()
            .map(|config| config.capability_declaration(&model))
            .unwrap_or_default();
        // No discovery step, and that is not an omission: the Messages protocol's model
        // listing carries no context window, so asking it could only produce a number
        // nobody declared. A model no source declares is refused with the reason — the
        // same rule the other adapter follows once its own discovery has failed.
        let resolved = pet_providers::resolve(
            &model,
            pet_providers::Declarations {
                command_line,
                product,
                provider: pet_providers::DeclaredLimits::default(),
            },
        )
        .map_err(|error| error.to_string())?;
        let capabilities = pet_providers::resolve_capabilities(
            resolved.limits,
            capabilities_declaration(args)?,
            product_capabilities,
            pet_providers::DeclaredCapabilities::default(),
        );
        note_effort_not_sent("anthropic_messages", effort);
        eprintln!("pet-harness: model {}", limits_line(&model, &resolved));
        eprintln!(
            "pet-harness: model {model}: capabilities {}",
            capabilities.capabilities().describe()
        );
        for line in capabilities.diagnostics() {
            eprintln!("pet-harness: {line}");
        }
        let target = target_for(
            LaunchConnection {
                connection_id: args.value("connection-id").unwrap_or_default(),
                protocol: "anthropic_messages",
                base_url,
                model,
                api_key_env,
                auth_mode: auth,
            },
            resolved.limits,
            capabilities.capabilities(),
        );
        return pet_harness::provider_factory::provider_for(&target)
            .map(|provider| (provider, target))
            .map_err(|error| error.to_string());
    }
    if protocol == Some("gemini_generate_content") {
        let base_url = args
            .value("base-url")
            .unwrap_or_else(|| "https://generativelanguage.googleapis.com/v1beta".to_string());
        let model = args
            .value("model")
            .ok_or_else(|| "--provider gemini needs --model".to_string())?;
        let api_key_env = args
            .value("api-key-env")
            .unwrap_or_else(|| "GEMINI_API_KEY".to_string());
        if std::env::var(&api_key_env)
            .ok()
            .filter(|key| !key.trim().is_empty())
            .is_none()
        {
            return Err(format!(
                "--provider gemini needs an API key in the {api_key_env} environment \
                 variable"
            ));
        }
        let product = product_config
            .as_ref()
            .map(|config| config.declaration(&model))
            .unwrap_or_default();
        let product_capabilities = product_config
            .as_ref()
            .map(|config| config.capability_declaration(&model))
            .unwrap_or_default();
        // No discovery step here either. This endpoint's `GET /models` *does* carry
        // `inputTokenLimit`/`outputTokenLimit`, so reading it is possible - but it would be a
        // second declaration path with its own matching rules and its own fixture, and a
        // listing nobody verified is exactly the invented window `limits` exists to refuse.
        // A run that states no window is refused with all three sources named.
        let resolved = pet_providers::resolve(
            &model,
            pet_providers::Declarations {
                command_line,
                product,
                provider: pet_providers::DeclaredLimits::default(),
            },
        )
        .map_err(|error| error.to_string())?;
        let capabilities = pet_providers::resolve_capabilities(
            resolved.limits,
            capabilities_declaration(args)?,
            product_capabilities,
            pet_providers::DeclaredCapabilities::default(),
        );
        note_effort_not_sent("gemini_generate_content", effort);
        eprintln!("pet-harness: model {}", limits_line(&model, &resolved));
        eprintln!(
            "pet-harness: model {model}: capabilities {}",
            capabilities.capabilities().describe()
        );
        for line in capabilities.diagnostics() {
            eprintln!("pet-harness: {line}");
        }
        let target = target_for(
            LaunchConnection {
                connection_id: args.value("connection-id").unwrap_or_default(),
                protocol: "gemini_generate_content",
                base_url,
                model,
                api_key_env,
                auth_mode: auth,
            },
            resolved.limits,
            capabilities.capabilities(),
        );
        return pet_harness::provider_factory::provider_for(&target)
            .map(|provider| (provider, target))
            .map_err(|error| error.to_string());
    }
    if protocol == Some("openai_responses") {
        // The fourth protocol. Its own default base: the Responses path lives under the same
        // `/v1` root as Chat Completions, but the request it takes is a different document
        // (top-level `input` items, `instructions`, `max_output_tokens`), so it is a protocol
        // and not a flag on the first one.
        let base_url = args
            .value("base-url")
            .unwrap_or_else(|| "https://api.openai.com/v1".to_string());
        let model = args
            .value("model")
            .ok_or_else(|| "--provider responses needs --model".to_string())?;
        let api_key_env = args
            .value("api-key-env")
            .unwrap_or_else(|| "OPENAI_API_KEY".to_string());
        // The mode decides whether a key is even looked for — the same rule the Chat
        // Completions branch states: `none` reads nothing from the environment.
        if auth == pet_providers::AuthMode::Bearer
            && std::env::var(&api_key_env)
                .ok()
                .filter(|key| !key.trim().is_empty())
                .is_none()
        {
            return Err(format!(
                "--provider responses needs an API key in the {api_key_env} environment \
                 variable (pass --auth-mode none for a local engine that authenticates \
                 nothing)"
            ));
        }
        // The same line the Chat Completions branch prints, for the same reason: a run that
        // sends no credential header must be able to say so.
        if auth == pet_providers::AuthMode::None {
            eprintln!(
                "pet-harness: auth none: no API key is read and no Authorization header is sent \
                 to {base_url}"
            );
        }
        let product = product_config
            .as_ref()
            .map(|config| config.declaration(&model))
            .unwrap_or_default();
        let product_capabilities = product_config
            .as_ref()
            .map(|config| config.capability_declaration(&model))
            .unwrap_or_default();
        // No discovery step, for the reason the Messages and GenerateContent branches state:
        // the model listing this endpoint offers carries no window, so asking it could only
        // produce a number nobody declared. A model no source declares is refused with the
        // reason, naming all three sources.
        let resolved = pet_providers::resolve(
            &model,
            pet_providers::Declarations {
                command_line,
                product,
                provider: pet_providers::DeclaredLimits::default(),
            },
        )
        .map_err(|error| error.to_string())?;
        let capabilities = pet_providers::resolve_capabilities(
            resolved.limits,
            capabilities_declaration(args)?,
            product_capabilities,
            pet_providers::DeclaredCapabilities::default(),
        );
        eprintln!("pet-harness: model {}", limits_line(&model, &resolved));
        eprintln!(
            "pet-harness: model {model}: capabilities {}",
            capabilities.capabilities().describe()
        );
        for line in capabilities.diagnostics() {
            eprintln!("pet-harness: {line}");
        }
        let target = target_for(
            LaunchConnection {
                connection_id: args.value("connection-id").unwrap_or_default(),
                protocol: "openai_responses",
                base_url,
                model,
                api_key_env,
                auth_mode: auth,
            },
            resolved.limits,
            capabilities.capabilities(),
        )
        // 同上：Responses 的字段是 `reasoning.effort`，声明照同一份走。
        .with_reasoning(effort, capabilities.reasoning_efforts);
        return pet_harness::provider_factory::provider_for(&target)
            .map(|provider| (provider, target))
            .map_err(|error| error.to_string());
    }
    // A11: this is the launch that names **neither** a provider nor a script, and it used to
    // start anyway — on a stub whose only turn answered "the harness has no script configured".
    // That process looks alive: it takes a turn, opens a store, writes events, and can never
    // say anything. A placeholder that impersonates a working backend is the silent fallback
    // this build refuses everywhere else (the `-32601 + implementedIn` rule, the shipped
    // `no model backend` sentence), so the launch is refused instead: `main` turns the message
    // into a non-zero exit, and the message names both flags that would have worked.
    let Some(path) = args.value("script") else {
        return Err(format!(
            "no model backend: this launch names neither --provider nor --script, so nothing \
             could answer a turn. Pass --script <file> to replay a recorded turn, or --provider \
             <{}> with --model <id> to reach a real endpoint",
            pet_harness::config_service::SUPPORTED_PROTOCOLS.join("|")
        ));
    };
    let script = {
        let text = std::fs::read_to_string(&path)
            .map_err(|error| format!("cannot read script {path}: {error}"))?;
        pet_providers::Script::from_json(&text)
            .map_err(|error| format!("script {path} is not a valid script: {error}"))?
    };
    let model = if script.model_id.trim().is_empty() {
        args.value("model").unwrap_or_default()
    } else {
        script.model_id.clone()
    };
    let product = product_config
        .as_ref()
        .map(|config| config.declaration(&model))
        .unwrap_or_default();
    let resolved = pet_providers::resolve(
        &model,
        pet_providers::Declarations {
            command_line,
            product,
            provider: script
                .limits
                .map(pet_providers::DeclaredLimits::from)
                .unwrap_or_default(),
        },
    )
    .map_err(|error| error.to_string())?;
    // The script may declare capabilities itself (a fixture that exercises a wire decision);
    // the operator and the product still outrank it, exactly as they do for the window.
    let script_capabilities = script
        .capabilities
        .as_ref()
        .map(pet_providers::DeclaredCapabilities::from_descriptor)
        .unwrap_or_default();
    let capabilities = pet_providers::resolve_capabilities(
        resolved.limits,
        capabilities_declaration(args)?,
        product_config
            .as_ref()
            .map(|config| config.capability_declaration(&model))
            .unwrap_or_default(),
        script_capabilities,
    );
    // The resolved declaration is what the scripted provider then states, so a CLI
    // override reaches the loop through the provider rather than around it.
    eprintln!(
        "pet-harness: scripted model {}",
        limits_line(&model, &resolved)
    );
    eprintln!(
        "pet-harness: scripted model {model}: capabilities {}",
        capabilities.capabilities().describe()
    );
    let script = script
        .with_limits(resolved.limits)
        .with_capabilities(capabilities.capabilities());
    // A scripted provider dials nothing, so its target names no endpoint: the identity it books
    // is the script's own model and nothing else. Empty is a fact here, not a default host.
    note_effort_not_sent("scripted", effort);
    let target = pet_harness::provider_factory::ModelTarget {
        connection_id: args.value("connection-id").unwrap_or_default(),
        model_id: model.clone(),
        protocol: "scripted".to_string(),
        endpoint: String::new(),
        endpoint_digest: String::new(),
        base_url: String::new(),
        api_key_env: String::new(),
        // 脚本不拨号，因此也没有"怎么证明自己"这回事：`bearer` 在这里不代表任何凭据，
        // 只代表这个字段没被撒谎（`provider_for` 根本不会被调用）。
        auth_mode: pet_providers::AuthMode::Bearer,
        limits: resolved.limits,
        capabilities: capabilities.capabilities(),
        // 脚本不拨号，档位也没有地方可写：一个脚本回放的是录下来的字节。
        reasoning_effort: pet_providers::ReasoningEffort::Unspecified,
        declared_reasoning_efforts: capabilities.reasoning_efforts,
    };
    Ok((
        Arc::new(pet_providers::ScriptedProvider::new(script)),
        target,
    ))
}

/// Books the connection and endpoint a launch resolved into every turn's cache identity.
///
/// One place, because there is one resolution: `provider_and_target` built the adapter from this
/// target, so the identity the usage rows state names the endpoint those rows were really sent
/// to. A launch that resolved its own endpoint again could book one deployment while dialling
/// another — which is exactly the defect the identity exists to make impossible
/// (CACHE review P2-1 `endpoint-identity-gap`).
fn book_endpoint_identity(
    config: &mut HarnessConfig,
    target: &pet_harness::provider_factory::ModelTarget,
) {
    config.loop_config.connection_id = target.connection_id.clone();
    config.loop_config.endpoint = target.endpoint.clone();
    config.loop_config.endpoint_digest = target.endpoint_digest.clone();
}

fn serve(args: Args) -> Result<i32, String> {
    if args.value("record").is_some() {
        return Err(
            "--record records one turn, and a served process may run any number of them; use \
             `pet-harness run --record <path>` to record a turn"
                .to_string(),
        );
    }
    let control_only = args.flag("schedule-control-only");
    if control_only
        && (!args.flag("stdio")
            || !args
                .value("root")
                .is_some_and(|root| PathBuf::from(root).join("harness.sqlite3").is_file())
            || !args
                .value("workspace")
                .is_some_and(|path| PathBuf::from(path).is_dir()))
    {
        return Err("schedule control requires stdio and an existing store and workspace".into());
    }
    let mut config = build_config(&args)?;
    let product = if control_only {
        None
    } else {
        product_model_config(&args)?
    };
    let policy = approval_policy(&args);
    let runtime = async_runtime()?;
    let outcome: Result<(i32, Option<Arc<Harness>>), String> = runtime.block_on(async move {
        // Built inside the runtime: resolving an undeclared model may ask the
        // endpoint (GET /models), and a refusal here happens before the store is
        // opened or any event is written.
        let provider = if control_only {
            None
        } else {
            let (provider, target) = provider_and_target(&args, product).await?;
            book_endpoint_identity(&mut config, &target);
            Some(provider)
        };
        let harness = Harness::open(config).map_err(|error| error.to_string())?.with_workflow(policy);
        let harness = Arc::new(match provider {
            Some(provider) => harness.with_provider(provider),
            None => harness,
        });
        if let Some(recovery) = harness.recovery() {
            if !recovery.settled.is_empty() {
                eprintln!(
                    "pet-harness: recovered {} unterminated turn(s) with no model calls and no tool reruns",
                    recovery.settled.len()
                );
            }
        }
        let server = if control_only { harness.schedule_control_server() } else { harness.server() };
        if args.flag("stdio") {
            let traced = std::env::var_os("PET_RPC_TRACE").is_some();
            if traced {
                eprintln!("pet-harness-trace: serve stdio waiting for the connection");
            }
            pet_rpc::run_stdio(Arc::clone(&server))
                .await
                .map_err(|error| error.to_string())?;
            if traced {
                eprintln!("pet-harness-trace: serve stdio connection ended, returning 0");
            }
            // The handle goes back out so the turns this connection was running can be
            // sealed after the runtime is gone — see the epilogue below.
            return Ok((0, Some(harness)));
        }
        #[cfg(windows)]
        {
            let name = pet_rpc::pipe_name_for(&harness.config().profile_id, &harness.config().root);
            eprintln!("pet-harness: listening on {name}");
            pet_rpc::run_named_pipe(Arc::clone(&server), name)
                .await
                .map_err(|error| error.to_string())?;
        }
        #[cfg(not(windows))]
        {
            let path =
                pet_rpc::unix_socket_path_for(&harness.config().root, &harness.config().profile_id);
            eprintln!("pet-harness: listening on {}", path.display());
            pet_rpc::run_unix_socket(Arc::clone(&server), path)
                .await
                .map_err(|error| error.to_string())?;
        }
        Ok((0, Some(harness)))
    });
    // A serve process lives exactly as long as its connection. The stdin read that
    // feeds the frame loop is a blocking read on a thread tokio cannot cancel, and
    // `Runtime::drop` waits for it: with the peer's pipe still open the process
    // stayed alive indefinitely after the connection had already ended (measured
    // 40 s after the idle-timeout close, then exit 0 in 51 ms once stdin closed),
    // holding the store lease and refusing the next instance. Bound that wait
    // instead of inheriting the client's lifetime.
    runtime.shutdown_timeout(Duration::from_millis(500));
    let (code, harness) = outcome?;
    // The runtime is gone, so no turn task can write any more: whatever this process
    // was still running is now ours to seal. Without this the turns stayed open, the
    // process exited 0 with an empty stderr, and the client kept showing a turn that
    // no longer had a process behind it (SERVE-INCIDENT-20261212).
    if let Some(harness) = harness {
        let settled = harness.settle_unfinished_turns();
        if !settled.is_empty() {
            eprintln!(
                "pet-harness: the connection ended while {} turn(s) were running; settled them as \
                 failed (interrupted_by_restart) with no model calls and no tool reruns: {}",
                settled.len(),
                settled.join(", ")
            );
        }
    }
    Ok(code)
}

/// `acp --stdio`: the thin ACP gateway (§9.2-a / §C4).
///
/// Built exactly like `serve` — same config, same provider, same policy, same store — because
/// "the same task truth" is the whole point of a thin gateway. Only the wire in front differs.
fn acp(args: Args) -> Result<i32, String> {
    if args.value("record").is_some() {
        return Err(
            "--record records one turn, and an ACP session may run any number of them; use \
             `pet-harness run --record <path>` to record a turn"
                .to_string(),
        );
    }
    if !args.flag("stdio") {
        return Err("`acp` speaks ACP over this process's stdin/stdout: pass --stdio".to_string());
    }
    let mut config = build_config(&args)?;
    let product = product_model_config(&args)?;
    let policy = approval_policy(&args);
    let runtime = async_runtime()?;
    let outcome = runtime.block_on(async move {
        let (provider, target) = provider_and_target(&args, product).await?;
        book_endpoint_identity(&mut config, &target);
        let harness = Harness::open(config)
            .map_err(|error| error.to_string())?
            .with_workflow(policy)
            .with_provider(provider);
        pet_harness::acp::serve_stdio(Arc::new(harness))
            .await
            .map_err(|error| error.to_string())?;
        Ok(0)
    });
    runtime.shutdown_timeout(Duration::from_millis(500));
    outcome
}

fn run_config(args: &Args) -> Result<HarnessConfig, String> {
    let timeout_ms = verifier_timeout_ms(args)?;
    let mut config = build_config(args)?;
    config.verifier_timeout_ms = Some(timeout_ms.unwrap_or(pet_loop::DEFAULT_VERIFIER_TIMEOUT_MS));
    Ok(config)
}

fn run(args: Args) -> Result<i32, String> {
    let mut config = run_config(&args)?;
    let product = product_model_config(&args)?;
    let task_path = args
        .value("task")
        .ok_or_else(|| "--task is required for `run`".to_string())?;
    let text = std::fs::read_to_string(&task_path)
        .map_err(|error| format!("cannot read task {task_path}: {error}"))?;
    let submission: serde_json::Value =
        serde_json::from_str(&text).map_err(|error| format!("task {task_path}: {error}"))?;
    let submission = with_verification(submission, args.value("verification").as_deref())?;
    let record_path = args.value("record").map(PathBuf::from);
    let workspace_root = workspace_root_for(&args);
    let runtime = async_runtime()?;
    let approval = one_shot_approval(&args);
    let (report, recorder) = runtime.block_on(async move {
        let (provider, target) = provider_and_target(&args, product).await?;
        book_endpoint_identity(&mut config, &target);
        let (provider, recorder) = match record_path {
            Some(path) => {
                let handle =
                    replay_entry::wrap_recording(provider, &target, &path, &workspace_root);
                (handle.provider(), Some(handle))
            }
            None => (provider, None),
        };
        let report = run_one_shot(config, submission, provider, approval).await?;
        Ok::<_, String>((report, recorder))
    })?;
    let summary = json!({
        "turnId": report.turn_id,
        "terminalState": terminal_state_name(report.terminal_state),
        "reasonCodes": report.reason_codes,
        "verificationId": report.verification_id,
        // The verdict the verifier actually returned, or "not_run" when none exists
        // (D4.5-A8). It is a separate ledger from the terminal state on purpose: a turn
        // can be stopped by a provider fact while the artifacts it already wrote pass
        // their independent check (W8-BUDGET ②), and a machine reader has to be able to
        // see both without parsing a sentence out of `reasonCodes`.
        "verificationStatus": verification_status_name(report.verification_verdict),
        "answer": report.answer,
        "modelCalls": report.model_calls,
        "toolExecutions": report.tool_executions,
        // What happened to every image the submission declared (D4.5-A9): which file, which
        // bytes, which mime, whether it went on the wire, and why not when it did not.
        "images": report.images,
        // The terminal's own partiality facts (D4.5-A8/A9), echoed here so a one-shot run
        // can be audited without opening the store: the durable event carries the same two.
        "partialResultsRef": report.terminal_event.payload.get("partialResultsRef"),
        "pendingItems": report.terminal_event.payload.get("pendingItems"),
        "rounds": report.rounds,
        "finalizationAttempts": report.finalization_attempts,
        // What the provider reported, what was estimated on its behalf for requests it
        // answered without a usage report, and what was reserved for requests it never
        // answered at all (W8-BUDGET ①). They are three numbers because they are three
        // facts; a reader that adds them up is doing so deliberately. A reservation is
        // not an estimate of anything served — nothing was served.
        "tokensMeasured": report.tokens_measured,
        "tokensEstimated": report.tokens_estimated,
        "tokensReserved": report.tokens_reserved,
        "usageComplete": report.usage_complete,
        "usageMissingRequests": report.usage_missing_requests,
        "usageReservedRequests": report.usage_reserved_requests,
        "requestUsage": report.request_usage,
        "finalizationRecords": report.finalization_records,
        // The cancel resolution, when this turn was cancelled: the very object the
        // durable `cancel_resolution` event carries (per-tool resolutions and the
        // deterministic facts), plus that event's id (D4.5-A6).
        "cancelResolution": report.cancel_resolution,
        "cancelResolutionEventId": report.cancel_resolution_event_id,
        "eventsWritten": report.events_written,
        "executionQuiescent": report.execution_quiescent,
        "sideEffectUnknown": report.side_effect_unknown,
        "terminalEventId": report.terminal_event_id,
        "terminalSequence": report.terminal_sequence,
        "exitCode": report.exit_code,
    });
    println!(
        "{}",
        serde_json::to_string_pretty(&summary).unwrap_or_else(|_| "{}".to_string())
    );
    if let Some(handle) = recorder {
        let fixture = handle
            .finish()
            .map_err(|error| format!("--record {}: {error}", handle.path().display()))?;
        let attempts = fixture.attempt_count();
        let requests = fixture.request_count();
        eprintln!(
            "pet-harness: recorded {attempts} attempt(s) over {requests} request(s) to {} \
             (fixture {:?})",
            handle.path().display(),
            fixture.fixture_id
        );
    }
    Ok(report.exit_code)
}

/// `import`: one-shot, offline projection of a legacy migration bundle.
///
/// The command opens the store (which takes the single-writer lease), verifies the
/// bundle byte for byte, validates every mint intent against the frozen event
/// contract, and writes the whole batch in one transaction. It builds no provider,
/// no tool registry and no verifier, so "no model call, no tool replay, no invented
/// verification" is a property of the wiring rather than a promise.
fn import(args: Args) -> Result<i32, String> {
    let root = args
        .value("root")
        .ok_or_else(|| "--root is required for `import`".to_string())?;
    let bundle = args
        .value("bundle")
        .ok_or_else(|| "--bundle is required for `import`".to_string())?;
    let profile = args
        .value("profile")
        .unwrap_or_else(|| "profile:local".to_string());
    if !pet_kernel::is_namespaced_id(&profile) {
        return Err(format!(
            "--profile must be a namespaced id like profile:local, got {profile:?}"
        ));
    }
    if !Path::new(&bundle).is_dir() {
        return Err(format!("--bundle {bundle} is not a directory"));
    }
    let epoch = pet_kernel::time::now_epoch_millis().max(1) as u64;
    let options =
        pet_store::StoreOptions::new(&root, &profile, &pet_harness::fresh_instance_id(), epoch);
    let store = match pet_store::Store::open(options) {
        Ok(store) => store,
        Err(error) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "ok": false,
                    "code": error.code(),
                    "message": error.to_string(),
                }))
                .unwrap_or_else(|_| "{}".to_string())
            );
            return Ok(3);
        }
    };
    let identity = pet_kernel::Identity::new(
        &profile,
        &pet_harness::fresh_instance_id(),
        store.instance_epoch(),
        "backend:local-harness",
        "session:import",
        "branch:main",
    );
    let import_options = pet_harness::import::ImportOptions {
        dry_run: args.flag("dry-run"),
    };
    match pet_harness::import::import_bundle(&store, &identity, Path::new(&bundle), import_options)
    {
        Ok(report) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "ok": true,
                    "store": store.root().display().to_string(),
                    "report": report,
                }))
                .unwrap_or_else(|_| "{}".to_string())
            );
            Ok(0)
        }
        Err(error) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "ok": false,
                    "code": error.code,
                    "message": error.message,
                }))
                .unwrap_or_else(|_| "{}".to_string())
            );
            Ok(3)
        }
    }
}

/// `verify-artifacts`: the store-free checker the artifacts verifier runs.
///
/// It is a subcommand of this same binary on purpose. The verifier already spawns
/// `pet-harness` for a command check, so reusing the executable it is running from
/// (`ArtifactVerifier` resolves `std::env::current_exe()`) needs no second install path,
/// no PATH lookup and no version skew between the harness and its checker — a shipped
/// harness always checks with the code it was built from.
///
/// Nothing here touches the store: no `Store::open`, no `HarnessConfig`, no recovery.
/// The harness that spawned this process still holds the single-writer lease, so a
/// checker that opened the store would turn every artifacts verification into a lease
/// failure — and, worse, a second writer on a live store.
fn verify_artifacts(args: Args) -> Result<i32, String> {
    let path = args
        .value("manifest")
        .ok_or_else(|| "verify-artifacts needs --manifest <file>".to_string())?;
    let text = std::fs::read_to_string(&path)
        .map_err(|error| format!("cannot read the manifest {path}: {error}"))?;
    let manifest: pet_kernel::ArtifactManifest = serde_json::from_str(&text)
        .map_err(|error| format!("manifest {path} is not a readable artifact manifest: {error}"))?;
    if manifest.version != pet_kernel::ARTIFACT_WIRE_VERSION {
        return Err(format!(
            "manifest {path} is version {:?}; this build reads {}",
            manifest.version,
            pet_kernel::ARTIFACT_WIRE_VERSION
        ));
    }
    let report = pet_harness::artifacts::check_manifest(&manifest);
    println!(
        "{}",
        serde_json::to_string_pretty(&report).unwrap_or_else(|_| "{}".to_string())
    );
    Ok(if report.ok {
        pet_harness::artifacts::EXIT_PASS
    } else {
        pet_harness::artifacts::EXIT_FAILED
    })
}

/// `pet-harness verify-delivery`: store-free isolated-delivery mechanical probe.
fn verify_delivery(args: Args) -> Result<i32, String> {
    use pet_harness::delivery_probe::{
        cli_exit_code, run_delivery_probe, DeliveryProbeOptions, EVIDENCE_DIR_NAME,
    };
    let deliverable = args
        .value("deliverable")
        .map(PathBuf::from)
        .ok_or_else(|| "verify-delivery needs --deliverable <dir>".to_string())?;
    let out = args
        .value("out")
        .map(PathBuf::from)
        .unwrap_or_else(|| deliverable.join(EVIDENCE_DIR_NAME));
    let mut options = DeliveryProbeOptions::new(&deliverable, &out);
    if let Some(slug) = args.value("slug") {
        options.slug = slug;
    }
    options.entry = args.value("entry");
    options.evidence_query = args.value("evidence-query");
    options.python = args.value("python").map(PathBuf::from);
    options.browser_executable = args.value("browser-executable").map(PathBuf::from);
    options.block_external = args.flag("block-external");
    for (flag, target) in [
        ("timeout-ms", &mut options.timeout_ms),
        (
            "first-frame-timeout-ms",
            &mut options.first_frame_timeout_ms,
        ),
        ("phase-gap-ms", &mut options.phase_gap_ms),
        ("frame-window-ms", &mut options.frame_window_ms),
    ] {
        if let Some(raw) = args.value(flag) {
            *target = raw
                .parse::<u64>()
                .map_err(|_| format!("verify-delivery --{flag} must be an integer, got {raw:?}"))?;
        }
    }
    if let Some(raw) = args.value("phase-frames") {
        options.phase_frames = raw.parse::<u32>().map_err(|_| {
            format!("verify-delivery --phase-frames must be an integer, got {raw:?}")
        })?;
    }
    if let Some(raw) = args.value("interaction-limit") {
        options.interaction_limit = raw.parse::<u32>().map_err(|_| {
            format!("verify-delivery --interaction-limit must be an integer, got {raw:?}")
        })?;
    }
    let evidence = run_delivery_probe(&options);
    let code = cli_exit_code(&evidence);
    let text = serde_json::to_string_pretty(&evidence)
        .map_err(|error| format!("cannot serialize delivery probe evidence: {error}"))?;
    println!("{text}");
    Ok(code)
}

/// `pet-harness skills [--workspace <dir>] [--json]`
///
/// The catalogue the tools report, from the same `scan()` the tools call: a page that showed
/// skills the model cannot see (or hid ones it can) would be a second answer to one question.
/// No store is opened, so this runs while a `serve` holds the single-writer lease.
fn skills(args: Args) -> Result<i32, String> {
    let workspace = args
        .value("workspace")
        .map(PathBuf::from)
        .unwrap_or_else(|| std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));
    let declaration = host_declaration();
    let declared = pet_tools::HostTools::parse(declaration.as_deref());
    // The table this build really offers, so a `requires-tools` declaration gets `present` or
    // `missing` instead of `unverifiable`. It comes from the same constructor a turn uses, and
    // the declaration carries no MCP servers, so building it connects to nothing; no store is
    // opened either, so this still runs while a `serve` holds the single-writer lease.
    let wiring = pet_tools::HostWiring::declared(&declared);
    let tool_names = tool_registry::host_registry(&workspace, wiring.clone()).names();
    let config = wiring.skills_config(&workspace).with_tool_names(tool_names);
    // The declaration is the cross-session default; a branch's own `skill.update` decisions
    // live in the store and are not read here (that would need the single-writer lease).
    let state = match &declared.skills_state_file {
        // One truth: when the host declared the settings file, the switches come out of it — the
        // same bytes `skill.list` and the settings page read. Answering from the launch snapshot
        // instead would make this command a second place that can go stale the moment the user (or
        // the model) flips a switch, which is exactly what the file exists to prevent.
        Some(path) => pet_tools::skills::SkillStateFile::new(path.clone())
            .state()
            .map_err(|reason| format!("skills: {reason}"))?,
        None => pet_tools::skills::SkillsState {
            disabled: declared.skills_disabled.clone(),
            source: format!("host declaration ({})", pet_tools::HOST_TOOLS_ENV),
            scanned_events: 0,
            scan_truncated: false,
        },
    };
    let mut document = pet_tools::skills::snapshot_json(&config, &state);
    if let Some(problem) = &declared.skills_problem {
        if let Some(object) = document.as_object_mut() {
            object.insert("declarationProblem".to_string(), json!(problem));
        }
    }
    println!(
        "{}",
        serde_json::to_string_pretty(&document).unwrap_or_else(|_| "{}".to_string())
    );
    Ok(0)
}

/// `pet-harness mcp status [--json]` — connects to each declared server once and prints the rows.
///
/// This is "test connection" for every enabled server at once, and it is also what a page shows
/// instead of guessing: a status without a connection would be a claim about now measured at an
/// unknown time. A server that fails is a row with its reason, so the command still exits 0 —
/// the report is the answer, and only a declaration this build cannot read at all is an error.
///
/// `authorize` and `callback` are two commands because they are two moments. `authorize` prints
/// the URL and exits with the issued `state` and PKCE verifier parked next to the token file;
/// `callback` is a *separate* process that redeems the URL the browser came back to. The
/// single-process flow this replaces required the user to keep one console in front of them for
/// the whole browser round trip, and a console that went away took the authorization with it.
fn mcp(args: Args) -> Result<i32, String> {
    let action = args
        .value("action")
        .or_else(|| {
            ["status", "authorize", "callback", "clear"]
                .into_iter()
                .find(|action| args.flag(action))
                .map(str::to_string)
        })
        .unwrap_or_else(|| "status".to_string());
    let declaration = host_declaration();
    let declared = pet_tools::HostTools::parse(declaration.as_deref());
    let servers = pet_tools::mcp::McpServers::from_host_tools(&declared);
    if action != "status" {
        let id = args
            .value("server")
            .ok_or("mcp authorize/callback/clear requires --server <id>")?;
        let server = servers
            .iter()
            .find(|server| server.server_id() == id)
            .ok_or("unknown MCP server")?;
        let pet_tools::mcp::Transport::Http(spec) = &server.doc().transport else {
            return Err("OAuth requires HTTP transport".to_string());
        };
        match action.as_str() {
            "authorize" => {
                let begun = pet_harness::mcp_source::begin(spec).map_err(|fault| fault.reason)?;
                println!("Open this authorization URL in a browser:\n{}", begun.url);
                // An interactive console gets its prompt back: the exchange is on disk, and
                // finishing it is a second command. A piped stdin is the older scripted shape —
                // it pasted the callback back into this process — and still works, so a caller
                // that already does that is not broken by the split.
                use std::io::{BufRead, IsTerminal, Read};
                if !std::io::stdin().is_terminal() {
                    let mut callback = String::new();
                    std::io::stdin()
                        .lock()
                        .take(16385)
                        .read_line(&mut callback)
                        .map_err(|_| "callback stdin read failed")?;
                    if callback.len() > 16384 {
                        return Err("callback URL too long".to_string());
                    }
                    if !callback.trim().is_empty() {
                        let path = pet_harness::mcp_source::complete(spec, &callback)
                            .map_err(|fault| fault.reason)?;
                        println!("Authorization saved to {}", path.display());
                        return Ok(0);
                    }
                }
                println!(
                    "Pending state saved to {}. Finish the authorization in another shell:\n  pet-harness mcp callback --server {}",
                    begun.pending_path.display(),
                    id
                );
            }
            "callback" => {
                use std::io::{BufRead, Read};
                let mut callback = String::new();
                std::io::stdin()
                    .lock()
                    .take(16385)
                    .read_line(&mut callback)
                    .map_err(|_| "callback stdin read failed")?;
                if callback.len() > 16384 {
                    return Err("callback URL too long".to_string());
                }
                let path = pet_harness::mcp_source::complete(spec, &callback)
                    .map_err(|fault| fault.reason)?;
                println!("Authorization saved to {}", path.display());
            }
            "clear" => {
                let path = pet_tools::mcp::oauth::clear(
                    spec.oauth.as_ref().ok_or("OAuth configuration missing")?,
                )
                .map_err(|fault| fault.reason)?;
                pet_harness::mcp_source::remove_pending(spec).map_err(|fault| fault.reason)?;
                println!("Cleared OAuth token file: {}. This CLI process retains no credentials; environment credentials were not changed.", path.display());
            }
            _ => {
                return Err("unknown mcp action; use status, authorize, callback, clear".to_string())
            }
        }
        return Ok(0);
    }
    let cancel = CancelToken::new();
    // Discovery is what opens each connection; the rows are the measurement.
    let tools = servers.discover_tools(&cancel);
    let mut document = servers.states_json();
    if let Some(object) = document.as_object_mut() {
        object.insert(
            "toolNames".to_string(),
            json!(tools
                .iter()
                .map(|tool| tool.descriptor().name)
                .collect::<Vec<String>>()),
        );
        object.insert("ok".to_string(), json!(true));
    }
    println!(
        "{}",
        serde_json::to_string_pretty(&document).unwrap_or_else(|_| "{}".to_string())
    );
    Ok(0)
}

fn doctor(args: Args) -> Result<i32, String> {
    let config = build_config(&args)?;
    match Harness::open(config) {
        Ok(harness) => {
            let report = harness.store().recovery_report();
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "ok": true,
                    "harnessVersion": env!("CARGO_PKG_VERSION"),
                    "target": build_target(),
                    "storeRoot": harness.store().root().display().to_string(),
                    "journalMode": report.journal_mode,
                    "synchronous": report.synchronous,
                    "quickCheck": report.quick_check,
                    "formatVersion": report.format_version,
                    "fsyncScope": report.fsync_scope,
                    "lastPublishedSequence": report.last_published_sequence,
                    "tailTruncation": report.truncation,
                    "recoveryAudit": report.audit,
                    "recoveryAuditLog": harness.store().audit_log(50).unwrap_or_default(),
                    "recovery": harness.recovery(),
                }))
                .unwrap_or_else(|_| "{}".to_string())
            );
            Ok(0)
        }
        Err(error) => {
            println!(
                "{}",
                serde_json::to_string_pretty(&json!({
                    "ok": false,
                    "code": error.code(),
                    "detail": error.to_string(),
                }))
                .unwrap_or_else(|_| "{}".to_string())
            );
            Ok(3)
        }
    }
}

/// `--verification <file>`: puts a verification spec into the submission.
///
/// Without a spec the turn still runs and ends `failed·verification_inconclusive` (D4.5-A8:
/// work is delivered, no verdict exists), so this flag is what turns "pet-harness run" into
/// a completion claim instead of an honest trial run — and what makes it usable from a
/// shell without hand-editing the task JSON.
/// A spec already in the task file is never overwritten: two different claims about how
/// the result will be checked is a mistake, not a merge.
fn with_verification(
    submission: serde_json::Value,
    path: Option<&str>,
) -> Result<serde_json::Value, String> {
    let Some(path) = path else {
        return Ok(submission);
    };
    let text = std::fs::read_to_string(path)
        .map_err(|error| format!("cannot read verification {path}: {error}"))?;
    let spec: serde_json::Value =
        serde_json::from_str(&text).map_err(|error| format!("verification {path}: {error}"))?;
    if !spec.is_object() {
        return Err(format!(
            "verification {path} must hold a JSON object describing the check ({{\"command\": [...], \"cwd\": \"...\"}})"
        ));
    }
    let mut submission = submission;
    let object = submission
        .as_object_mut()
        .ok_or_else(|| "the task JSON must be an object".to_string())?;
    match object.get("verification") {
        Some(existing) if !existing.is_null() => Err(
            "the task already carries `verification`; drop it or drop --verification".to_string(),
        ),
        _ => {
            object.insert("verification".to_string(), spec);
            Ok(submission)
        }
    }
}

/// The terminal state's **wire** spelling (`budget_exhausted`, not `budgetexhausted`).
///
/// `format!("{:?}").to_lowercase()` glued the two words together, so the one-shot summary
/// disagreed with every other surface about the same value: `cargo run` reported
/// `budgetexhausted` while the event and the panel report `budget_exhausted`
/// (`evidence/45/d1-coding/runs/d1c-deny`). One name, taken from the type itself.
fn terminal_state_name(state: pet_kernel::TerminalState) -> String {
    serde_json::to_value(state)
        .ok()
        .and_then(|value| value.as_str().map(str::to_string))
        .unwrap_or_else(|| format!("{state:?}").to_lowercase())
}

/// The verifier's verdict as a machine field, or `not_run` when no verdict exists.
///
/// W8-BUDGET ②: the terminal state answers "how did the turn end" and this answers "was
/// the work judged, and how". The sample that made the two inseparable in practice
/// (`t05-table`) ended `failed·provider_error` with the artifacts verified green, and the
/// summary said neither. `not_run` is its own value rather than a `null` so a reader can
/// tell "nothing judged this" from "a verdict field somebody dropped".
fn verification_status_name(verdict: Option<pet_kernel::Verdict>) -> &'static str {
    match verdict {
        Some(pet_kernel::Verdict::Verified) => "verified",
        Some(pet_kernel::Verdict::Failed) => "failed",
        Some(pet_kernel::Verdict::Inconclusive) => "inconclusive",
        Some(pet_kernel::Verdict::ManualRequired) => "manual_required",
        None => "not_run",
    }
}

/// One-shot needs a human for `ask`, and there is none: `allow` stays the default (it
/// is what an unattended run means), while `--approval ask|deny` is how a caller makes
/// the run strict.
fn one_shot_approval(args: &Args) -> ApprovalPolicy {
    match args.value("approval").as_deref() {
        Some("ask") => ApprovalPolicy::Ask,
        Some("deny") => ApprovalPolicy::Deny,
        _ => ApprovalPolicy::Allow,
    }
}

fn approval_policy(args: &Args) -> ApprovalPolicy {
    match args.value("approval").as_deref() {
        Some("allow") => ApprovalPolicy::Allow,
        Some("deny") => ApprovalPolicy::Deny,
        _ => ApprovalPolicy::Ask,
    }
}
#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(label: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!(
            "pet-harness-cli-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).expect("scratch dir");
        dir
    }

    fn args(items: &[&str]) -> Args {
        parse_args(items.iter().map(|item| item.to_string()).collect()).expect("parse")
    }

    #[test]
    fn verification_timeout_uses_pet_loop_bounds_and_rejects_invalid_values() {
        assert_eq!(verifier_timeout_ms(&args(&[])).expect("unstated"), None);
        for timeout in [
            pet_loop::MIN_VERIFIER_TIMEOUT_MS,
            pet_loop::MAX_VERIFIER_TIMEOUT_MS,
        ] {
            assert_eq!(
                verifier_timeout_ms(&args(&["--verify-timeout-ms", &timeout.to_string()]))
                    .expect("boundary"),
                Some(timeout)
            );
        }
        for raw in ["0", "", "-1", "249", "3600001", "18446744073709551616"] {
            let error = verifier_timeout_ms(&args(&["--verify-timeout-ms", raw]))
                .expect_err("invalid timeout must fail closed");
            assert!(error.contains("--verify-timeout-ms"), "{error}");
        }
        let help = help_text();
        assert!(help.contains("[--verify-timeout-ms <n>]"), "{help}");
        assert!(
            help.contains("pet-loop's existing default applies"),
            "{help}"
        );
    }

    #[test]
    fn an_unstated_verifier_timeout_explicitly_selects_the_default() {
        let root = scratch("default-verifier");
        let parsed = args(&["--root", root.to_str().unwrap()]);
        assert_eq!(build_config(&parsed).unwrap().verifier_timeout_ms, None);
        assert_eq!(
            run_config(&parsed).unwrap().verifier_timeout_ms,
            Some(pet_loop::DEFAULT_VERIFIER_TIMEOUT_MS)
        );
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn an_explicit_verifier_timeout_is_passed_in_the_run_config() {
        let root = scratch("explicit-verifier");
        let parsed = args(&[
            "--root",
            root.to_str().unwrap(),
            "--verify-timeout-ms",
            "2500",
        ]);
        assert_eq!(run_config(&parsed).unwrap().verifier_timeout_ms, Some(2500));
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_launch_names_the_protocol_its_provider_speaks() {
        let root = scratch("protocol");
        let base = root.to_str().expect("path");
        // Nothing stated: the first protocol, which is what every earlier launch meant.
        let plain = build_config(&args(&["--root", base])).expect("config");
        assert_eq!(plain.protocol, "openai_chat");
        let openai =
            build_config(&args(&["--root", base, "--provider", "openai"])).expect("config");
        assert_eq!(openai.protocol, "openai_chat");
        let anthropic =
            build_config(&args(&["--root", base, "--provider", "anthropic"])).expect("config");
        assert_eq!(anthropic.protocol, "anthropic_messages");
        // Every protocol the panel may offer is one this binary can launch — and the
        // *protocol id itself* is a launch value, so the product never needs a
        // protocol→flag table of its own. The short spellings are the convenience.
        for protocol in pet_harness_protocols() {
            let by_id = build_config(&args(&["--root", base, "--provider", protocol]))
                .unwrap_or_else(|error| panic!("--provider {protocol} was refused: {error}"));
            assert_eq!(by_id.protocol, protocol);
        }
        for (spelling, protocol) in [
            ("openai", "openai_chat"),
            ("anthropic", "anthropic_messages"),
            ("gemini", "gemini_generate_content"),
            ("responses", "openai_responses"),
        ] {
            let by_spelling = build_config(&args(&["--root", base, "--provider", spelling]))
                .unwrap_or_else(|error| panic!("--provider {spelling} was refused: {error}"));
            assert_eq!(by_spelling.protocol, protocol);
            assert!(
                pet_harness_protocols().contains(&protocol),
                "the spelling {spelling} names a protocol the panel cannot offer"
            );
        }
        // A provider this build does not speak is refused by name, not silently mapped.
        // The example is a protocol that has no adapter at all: `responses` used to be the
        // example and became a provider the launch must *accept* once its adapter and
        // recorded-wire tests landed (D2, W21), so the negative case moved to a name nobody
        // implements rather than being dropped.
        let error = build_config(&args(&["--root", base, "--provider", "cohere"]))
            .expect_err("an unknown provider is not a launch option");
        assert!(
            error.contains("anthropic"),
            "the refusal lists what it can speak: {error}"
        );
    }

    fn pet_harness_protocols() -> Vec<&'static str> {
        pet_harness::config_service::SUPPORTED_PROTOCOLS.to_vec()
    }

    #[test]
    fn the_memory_switch_is_a_launch_fact_with_on_as_the_unstated_default() {
        let root = scratch("memory-switch");
        let base = root.to_str().expect("path");
        assert!(
            build_config(&args(&["--root", base]))
                .expect("config")
                .memory_enabled,
            "a launch that says nothing keeps the behaviour every earlier build had"
        );
        assert!(
            build_config(&args(&["--root", base, "--memory", "on"]))
                .expect("config")
                .memory_enabled
        );
        assert!(
            !build_config(&args(&["--root", base, "--memory", "off"]))
                .expect("config")
                .memory_enabled
        );
        // `--flag=value` is the same argument (clap_lite's other spelling).
        assert!(
            !build_config(&args(&["--root", base, "--memory=off"]))
                .expect("config")
                .memory_enabled
        );
        // A value nobody knows is refused rather than rounded to either side.
        for raw in ["maybe", "", "0", "false"] {
            let error = build_config(&args(&["--root", base, "--memory", raw]))
                .expect_err("an unknown spelling is not a switch position");
            assert!(error.contains("--memory"), "{error}");
        }
        // A bare flag is the same refusal: the caller stated something we cannot read.
        let error = build_config(&args(&["--root", base, "--memory"]))
            .expect_err("a valueless --memory is refused");
        assert!(error.contains("on|off"), "{error}");
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_help_lists_the_memory_switch_it_accepts() {
        let help = help_text();
        assert!(help.contains("[--memory on|off]"), "{help}");
        assert!(
            help.contains("Short-term conversation history is not this switch"),
            "{help}"
        );
    }

    #[test]
    fn the_capability_declaration_is_read_from_the_flag_or_a_file_and_refused_otherwise() {
        let root = scratch("capabilities");
        let inline = args(&["--capabilities", r#"{"imageInput": true}"#]);
        let declared = capabilities_declaration(&inline).expect("inline declaration");
        assert_eq!(
            declared.image_input,
            Some(pet_kernel::ports::CapabilityState::Supported)
        );
        // A shell that mangles quotes is not a reason to mis-declare a model: @file works.
        let path = root.join("caps.json");
        std::fs::write(&path, r#"{"toolCalling": "unsupported"}"#).expect("caps file");
        let from_file = args(&["--capabilities", &format!("@{}", path.display())]);
        let declared = capabilities_declaration(&from_file).expect("file declaration");
        assert_eq!(
            declared.tool_calling,
            Some(pet_kernel::ports::CapabilityState::Unsupported)
        );
        // Anything this build cannot read exactly is refused before a provider exists.
        for bad in [
            args(&["--capabilities", r#"{"image_inputt": true}"#]),
            args(&["--capabilities", r#"{"imageInput": "maybe"}"#]),
            args(&["--capabilities", "@"]),
            args(&["--capabilities", "not json"]),
        ] {
            let error = capabilities_declaration(&bad).expect_err("must be refused");
            assert!(error.contains("--capabilities"), "{error}");
        }
        // No flag at all declares nothing, and nothing stays unknown.
        let none = capabilities_declaration(&args(&[])).expect("absent");
        assert!(none.is_empty());
        let _ = std::fs::remove_dir_all(&root);
    }

    /// 档位是这一次运行的意图，打错的词必须当场拒绝。
    ///
    /// 最坏的失败是安静的那种：操作者以为自己调深了思考，线上的请求却和之前一个字节不差。
    #[test]
    fn the_reasoning_level_is_read_from_the_flag_and_a_misspelling_is_refused() {
        let absent = reasoning_effort(&args(&[])).expect("absent means no opinion");
        assert_eq!(absent, pet_providers::ReasoningEffort::Unspecified);
        for (spelling, expected) in [
            ("none", pet_providers::ReasoningEffort::None),
            ("minimal", pet_providers::ReasoningEffort::Minimal),
            ("low", pet_providers::ReasoningEffort::Low),
            ("medium", pet_providers::ReasoningEffort::Medium),
            ("high", pet_providers::ReasoningEffort::High),
            ("xhigh", pet_providers::ReasoningEffort::XHigh),
            ("max", pet_providers::ReasoningEffort::Max),
        ] {
            assert_eq!(
                reasoning_effort(&args(&["--reasoning-effort", spelling])).expect("level"),
                expected,
                "{spelling}"
            );
            // `--flag=value` 是同一个参数（clap_lite 的两种写法）。
            assert_eq!(
                reasoning_effort(&args(&[&format!("--reasoning-effort={spelling}")]))
                    .expect("level"),
                expected,
                "{spelling}"
            );
        }
        for bad in ["hgih", "", "HIGHEST"] {
            let error =
                reasoning_effort(&args(&["--reasoning-effort", bad])).expect_err("must be refused");
            assert!(error.contains("--reasoning-effort"), "{error}");
            assert!(
                error.contains("none, minimal, low, medium, high"),
                "{error}"
            );
        }
        // 帮助里必须能搜到它 —— 验收时就是搜 `--help` 找这个参数。
        let help = help_text();
        assert!(
            help.contains("[--reasoning-effort none|minimal|low|medium|high|xhigh|max]"),
            "the synopsis has to name the flag: {help}"
        );
        assert!(
            help.contains("only reaches the wire when"),
            "and it has to say when the level is actually sent: {help}"
        );
    }

    #[test]
    fn the_execution_tier_is_stated_on_the_command_line_and_nothing_else_decides_it() {
        // W9-EXEC-TIER: the visible tier is the launch statement, the old flag is its older
        // spelling, and the two cannot disagree in silence.
        let root = scratch("exec-tier");
        let base = ["serve", "--root", &root.display().to_string()];

        // Nothing stated: the pre-tier behaviour, unchanged (`None`, not a default tier).
        let plain = build_config(&args(&base)).expect("config");
        assert_eq!(plain.policy.exec_tier_now(), None);

        for (raw, expected) in [
            ("read-only", pet_permission::ExecTier::ReadOnly),
            ("workspace", pet_permission::ExecTier::Workspace),
            ("host-auto", pet_permission::ExecTier::HostAuto),
        ] {
            let mut argv = base.to_vec();
            argv.push("--exec-tier");
            argv.push(raw);
            let config = build_config(&args(&argv)).expect("config");
            assert_eq!(config.policy.exec_tier_now(), Some(expected), "{raw}");
        }

        // The compatibility flag is the workspace tier, not a fourth answer.
        let mut flagged = base.to_vec();
        flagged.push("--allow-interpreters");
        let config = build_config(&args(&flagged)).expect("config");
        assert_eq!(
            config.policy.exec_tier_now(),
            Some(pet_permission::ExecTier::Workspace)
        );

        // A typo is refused before a store is opened — never coerced to a default, because
        // "workspace" as a fallback for a misspelling would be an authorization nobody
        // asked for.
        let mut typo = base.to_vec();
        typo.push("--exec-tier");
        typo.push("readonly");
        let error = build_config(&args(&typo)).expect_err("a misspelled tier must be refused");
        assert!(
            error.contains("read-only") && error.contains("host-auto"),
            "{error}"
        );

        // read-only plus the interpreter grant is a contradiction, not a precedence puzzle.
        let mut both = base.to_vec();
        both.push("--exec-tier");
        both.push("read-only");
        both.push("--allow-interpreters");
        let error = build_config(&args(&both)).expect_err("a contradiction must be refused");
        assert!(error.contains("allow-interpreters"), "{error}");

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_model_flag_reaches_the_loop_configuration() {
        // The flag used to configure only the adapter; the request body kept saying
        // `test-model`, and every real endpoint answered 400.
        let root = scratch("model");
        let parsed = args(&[
            "serve",
            "--root",
            &root.display().to_string(),
            "--provider",
            "openai",
            "--model",
            "deepseek-v4-flash",
        ]);
        let config = build_config(&parsed).expect("config");
        assert_eq!(config.loop_config.model_id, "deepseek-v4-flash");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_model_that_was_never_configured_is_not_invented() {
        let root = scratch("no-model");
        let parsed = args(&["serve", "--root", &root.display().to_string()]);
        let config = build_config(&parsed).expect("config");
        assert!(
            config.loop_config.model_id.is_empty(),
            "a default model name would stand in for the user's choice: {:?}",
            config.loop_config.model_id
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_verification_file_is_merged_into_the_task() {
        let dir = scratch("verification");
        let spec = dir.join("verify.json");
        std::fs::write(
            &spec,
            r#"{"command": ["cmd", "/c", "type", "D:/w/out.docx"], "cwd": "D:/w"}"#,
        )
        .expect("spec");
        let submission = json!({"text": "do it"});
        let merged = with_verification(submission, Some(&spec.display().to_string()))
            .expect("the flag fills the missing spec");
        assert_eq!(merged["verification"]["cwd"], "D:/w");
        // Without the flag nothing is invented.
        let untouched = with_verification(json!({"text": "do it"}), None).expect("no flag");
        assert!(untouched.get("verification").is_none());
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn a_second_verification_claim_is_refused_instead_of_merged() {
        let dir = scratch("verification-conflict");
        let spec = dir.join("verify.json");
        std::fs::write(&spec, r#"{"command": ["cmd"], "cwd": "D:/w"}"#).expect("spec");
        let error = with_verification(
            json!({"text": "do it", "verification": {"command": ["cmd"], "cwd": "D:/other"}}),
            Some(&spec.display().to_string()),
        )
        .expect_err("two ways to check the same result is a mistake");
        assert!(error.contains("already carries"), "{error}");
        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn one_shot_approval_is_explicit_and_defaults_to_allow() {
        // An unattended run has nobody to ask, so `allow` stays the default; the flag
        // is how a caller makes the run strict.
        let root = scratch("one-shot-approval");
        let base = ["run", "--root", &root.display().to_string()];
        assert_eq!(
            one_shot_approval(
                &parse_args(base.iter().map(|item| item.to_string()).collect()).expect("parse")
            ),
            ApprovalPolicy::Allow
        );
        let ask = [
            "run",
            "--root",
            &root.display().to_string(),
            "--approval",
            "ask",
        ];
        assert_eq!(
            one_shot_approval(
                &parse_args(ask.iter().map(|item| item.to_string()).collect()).expect("parse")
            ),
            ApprovalPolicy::Ask
        );
        let deny = [
            "run",
            "--root",
            &root.display().to_string(),
            "--approval",
            "deny",
        ];
        assert_eq!(
            one_shot_approval(
                &parse_args(deny.iter().map(|item| item.to_string()).collect()).expect("parse")
            ),
            ApprovalPolicy::Deny
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The hook switch is a launch statement: unstated, the process installs no builtin and
    /// every turn is the one it sent before the switch existed; `--step-ceiling-hook` states
    /// it, and `hooks_wiring` installs the builtin for each session.
    #[test]
    fn the_step_ceiling_hook_is_stated_on_the_launch() {
        let root = scratch("step-ceiling-hook");
        let plain =
            build_config(&args(&["run", "--root", &root.display().to_string()])).expect("config");
        assert!(
            !plain.step_ceiling_hook,
            "a launch that states nothing registers no hook"
        );
        let stated = build_config(&args(&[
            "run",
            "--root",
            &root.display().to_string(),
            "--step-ceiling-hook",
        ]))
        .expect("config");
        assert!(
            stated.step_ceiling_hook,
            "the flag is how an operator asks for the builtin"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The wall clock is a budget dimension like the other two, so it has to be statable.
    ///
    /// Before this, a run could only ever use the 30-minute default, which made the
    /// dimension impossible to exercise against a real endpoint — and that is why
    /// `budget_wall_clock` had no real sample (D4.5-A4).
    #[test]
    fn the_wall_clock_ceiling_is_configurable() {
        let root = scratch("max-wall-clock");
        let plain =
            build_config(&args(&["run", "--root", &root.display().to_string()])).expect("config");
        assert_eq!(
            plain.loop_config.budget.max_wall_clock_ms,
            30 * 60 * 1000,
            "the default is the documented one"
        );
        let stated = build_config(&args(&[
            "run",
            "--root",
            &root.display().to_string(),
            "--max-wall-clock-ms",
            "1500",
        ]))
        .expect("config");
        assert_eq!(stated.loop_config.budget.max_wall_clock_ms, 1_500);
        for bad in ["0", "soon", "-5"] {
            let error = build_config(&args(&[
                "run",
                "--root",
                &root.display().to_string(),
                "--max-wall-clock-ms",
                bad,
            ]))
            .expect_err("an unusable ceiling must be refused, not defaulted");
            assert!(error.contains("--max-wall-clock-ms"), "{bad}: {error}");
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A ceiling saved in the settings document is the third statement a turn has to rank.
    ///
    /// `--max-wall-clock-ms` (and a goal's own remaining bound) are statements about *this*
    /// turn and win; only a turn nobody stated a ceiling for adopts the stored number. The
    /// turn construction that calls [`pet_harness::config_service::apply_stated_wall_clock`]
    /// lives beside the runner; what is pinned here is the launch half it reads — the flag
    /// this helper refuses to overrule.
    #[test]
    fn a_launch_wall_clock_statement_outranks_a_stored_one() {
        let root = scratch("wall-clock-precedence");
        let root_text = root.display().to_string();
        let stored = Some(600_000);

        let unstated = build_config(&args(&["run", "--root", &root_text])).expect("config");
        let mut adopted = unstated.loop_config.clone();
        assert!(
            pet_harness::config_service::apply_stated_wall_clock(&mut adopted, stored),
            "nobody stated a ceiling, so the document's becomes this turn's"
        );
        assert_eq!(adopted.wall_clock_limit_ms(), Some(600_000));

        let stated = build_config(&args(&[
            "run",
            "--root",
            &root_text,
            "--max-wall-clock-ms",
            "1500",
        ]))
        .expect("config");
        let mut kept = stated.loop_config.clone();
        assert!(
            !pet_harness::config_service::apply_stated_wall_clock(&mut kept, stored),
            "an explicit launch statement wins over the document"
        );
        assert_eq!(kept.wall_clock_limit_ms(), Some(1_500));

        // Nothing stored and nothing stated: the launch default stays, and it stays a
        // default — not a ceiling the turn is silently given.
        let mut silent = unstated.loop_config.clone();
        assert!(!pet_harness::config_service::apply_stated_wall_clock(
            &mut silent,
            None
        ));
        assert_eq!(
            silent.budget.max_wall_clock_ms,
            pet_loop::DEFAULT_MAX_WALL_CLOCK_MS
        );
        assert_eq!(silent.wall_clock_limit_ms(), None);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_request_ceiling_is_configurable() {
        let root = scratch("max-requests");
        let plain =
            build_config(&args(&["run", "--root", &root.display().to_string()])).expect("config");
        assert_eq!(
            plain.loop_config.budget.max_model_requests, None,
            "the default is no explicit request ceiling"
        );
        assert_eq!(plain.loop_config.request_limit(), None);
        assert!(!plain.loop_config.request_limit_explicit);
        let tight = build_config(&args(&[
            "run",
            "--root",
            &root.display().to_string(),
            "--max-requests",
            "4",
        ]))
        .expect("config");
        assert_eq!(tight.loop_config.budget.max_model_requests, Some(4));
        assert_eq!(tight.loop_config.request_limit(), Some(4));
        assert!(tight.loop_config.request_limit_explicit);
        let refused = build_config(&args(&[
            "run",
            "--root",
            &root.display().to_string(),
            "--max-requests",
            "0",
        ]))
        .expect_err("a zero request ceiling can never make progress");
        assert!(refused.contains("at least 1"), "{refused}");
        for bad in ["-3", "many", "4.5"] {
            let refused = build_config(&args(&[
                "run",
                "--root",
                &root.display().to_string(),
                "--max-requests",
                bad,
            ]))
            .expect_err("an unusable request ceiling must be refused");
            assert!(refused.contains("--max-requests"), "{bad}: {refused}");
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The help must not read as "fill in the output ceiling": the window is the fact a user can
    /// be asked for, and the ceiling is this build's decision (AUTO-MODEL Task A, review Minor).
    #[test]
    fn the_help_asks_for_the_window_and_says_the_ceiling_is_decided_here() {
        let help = help_text();
        assert!(
            help.contains("A model's contextWindow is a fact"),
            "the window is still the fact a user may have to state: {help}"
        );
        assert!(
            help.contains("The maxOutputTokens ceiling is not required"),
            "the help has to say the ceiling is not something to supply: {help}"
        );
        assert!(
            help.contains("derived as a conservative share of the window"),
            "and it has to say who decides it, and how: {help}"
        );
        // The two flags are independent options, not a pair to be filled together.
        assert!(
            help.contains("[--context-window <tokens>] [--max-output-tokens <tokens>]"),
            "the synopsis must not present them as one bracketed pair: {help}"
        );
    }

    /// The stderr line an operator reads: a declared ceiling names its source, a derived one says
    /// so. Printing "declared by …" for a number this build picked would be the same class of
    /// untruth as asking the user to supply it.
    #[test]
    fn the_limits_line_separates_a_stated_ceiling_from_a_derived_one() {
        let derived = pet_providers::resolve(
            "m",
            pet_providers::Declarations {
                command_line: pet_providers::DeclaredLimits {
                    context_window: Some(131_072),
                    max_output_tokens: None,
                },
                ..Default::default()
            },
        )
        .expect("a window alone resolves");
        let line = limits_line("m", &derived);
        assert!(
            line.contains(
                "contextWindow 131072 (declared by --context-window/--max-output-tokens)"
            ),
            "{line}"
        );
        assert!(
            line.contains("derived from the window"),
            "a derived ceiling must say it was derived: {line}"
        );
        assert!(
            !line.contains("maxOutputTokens 8192 (declared by"),
            "a derived ceiling must never be attributed to a source: {line}"
        );

        let stated = pet_providers::resolve(
            "m",
            pet_providers::Declarations {
                command_line: pet_providers::DeclaredLimits {
                    context_window: Some(131_072),
                    max_output_tokens: Some(4_096),
                },
                ..Default::default()
            },
        )
        .expect("both stated");
        let line = limits_line("m", &stated);
        assert!(
            line.contains("maxOutputTokens 4096 (declared by")
                && !line.contains("derived from the window"),
            "{line}"
        );
    }

    /// X15: the ceiling and the bill are two different numbers, and the help text is where a
    /// user learns that — the same turn's reason code states both, and a page that said
    /// "N requests" without the wrap-up would be contradicted by its own `modelCalls`.
    #[test]
    fn the_help_text_says_that_the_ceiling_counts_work_requests() {
        let help = help_text();
        assert!(
            help.contains("--max-requests states an explicit hard ceiling on **work** requests"),
            "the ceiling's unit has to be stated: {help}"
        );
        assert!(
            help.contains("no request-count ceiling")
                && help.contains("there is no whole-turn token ceiling"),
            "the help has to state that neither ceiling is imposed by default: {help}"
        );
        assert!(
            help.contains("N+1"),
            "the help has to give the bill for a triggered turn, not only the ceiling: {help}"
        );
        assert!(
            help.contains("one further request with no tools attached")
                && help.contains("exactly one"),
            "and it has to say there is exactly one such request, so the number stays bounded: \
             {help}"
        );
        assert!(
            help.contains("`modelCalls` is the total"),
            "the help names where the two numbers can be read back: {help}"
        );
    }

    #[test]
    fn an_unknown_provider_is_refused_by_name() {
        // A11 removed the placeholder turn a launch with no backend used to start on, so the
        // only thing this can still fall back to is a named refusal: `--provider` must be one of
        // the protocols this build encodes before anything is dialled (or scripted).
        let root = scratch("provider");
        let parsed = args(&[
            "serve",
            "--root",
            &root.display().to_string(),
            "--provider",
            "openai-compatibleish",
            "--model",
            "m",
        ]);
        let error = build_config(&parsed).expect_err("unknown provider");
        assert!(error.contains("openai"), "{error}");
        let _ = std::fs::remove_dir_all(&root);
    }

    // -- declared model limits: strict, explicit, no silent default ----------

    #[test]
    fn an_unparsable_or_zero_limit_is_refused_instead_of_ignored() {
        let root = scratch("limits-invalid");
        let root_text = root.display().to_string();
        let base = |extra: &[&str]| {
            let mut items = vec!["run", "--root", root_text.as_str()];
            items.extend_from_slice(extra);
            args(&items)
        };
        // The old code was `parse().ok().unwrap_or(512)`: every one of these ran at
        // 512 tokens without a word.
        let cases: Vec<(Vec<&str>, &str)> = vec![
            (vec!["--max-tokens", "abc"], "--max-tokens"),
            (vec!["--max-tokens", "0"], "--max-tokens"),
            (vec!["--max-tokens", "-5"], "--max-tokens"),
            (vec!["--context-window", "abc"], "--context-window"),
            (vec!["--context-window", "0"], "--context-window"),
            (vec!["--max-output-tokens", "12x"], "--max-output-tokens"),
        ];
        for (flags, expected) in cases {
            let error = build_config(&base(&flags)).expect_err(&format!("{flags:?} is invalid"));
            assert!(
                error.contains(expected),
                "{flags:?} must name {expected}: {error}"
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Two different contradictions, two different seams (AUTO-MODEL Task A):
    ///
    /// * the model's own `maxOutputTokens > contextWindow` is a broken **fact**, and it is
    ///   refused by the resolver — the same place the window-only form is accepted, before a
    ///   request is ever built;
    /// * the caller's `--max-tokens > --context-window` is a broken **ask**, refused at config
    ///   time as it always was.
    #[test]
    fn an_answer_ceiling_larger_than_the_window_is_refused_with_both_numbers() {
        let root = scratch("limits-inconsistent");
        let root_text = root.display().to_string();
        let stated = command_line_declaration(&args(&[
            "serve",
            "--root",
            &root_text,
            "--context-window",
            "4096",
            "--max-output-tokens",
            "8192",
        ]))
        .expect("one number or two, both parse");
        let error = pet_providers::resolve(
            "m",
            pet_providers::Declarations {
                command_line: stated,
                ..Default::default()
            },
        )
        .expect_err("a ceiling above its own window is not a model fact");
        let message = error.to_string();
        assert!(message.contains("8192"), "{message}");
        assert!(message.contains("4096"), "{message}");
        let capped = args(&[
            "serve",
            "--root",
            &root_text,
            "--context-window",
            "4096",
            "--max-output-tokens",
            "2048",
            "--max-tokens",
            "5000",
        ]);
        let error = build_config(&capped).expect_err("caller cap above the window");
        assert!(error.contains("--max-tokens"), "{error}");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_caller_ceiling_is_optional_and_has_no_default() {
        let root = scratch("limits-no-cap");
        let config =
            build_config(&args(&["run", "--root", &root.display().to_string()])).expect("config");
        assert_eq!(
            config.loop_config.max_output_tokens, None,
            "512 was the silent default this replaced"
        );
        let with_cap = build_config(&args(&[
            "run",
            "--root",
            &root.display().to_string(),
            "--max-tokens",
            "700",
        ]))
        .expect("config");
        assert_eq!(with_cap.loop_config.max_output_tokens, Some(700));
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_turn_token_budget_is_optional_and_strict_when_stated() {
        // Unstated: there is no whole-turn token ceiling, so the config keeps `None`.
        let root = scratch("budget-tokens");
        let root_text = root.display().to_string();
        let absent = build_config(&args(&["run", "--root", &root_text])).expect("config");
        assert_eq!(absent.loop_config.budget.max_tokens, None);
        assert_eq!(absent.loop_config.budget.token_ceiling(), None);
        // Stated: the number is the caller's, and the other two budgets are untouched.
        let explicit = build_config(&args(&[
            "run",
            "--root",
            &root_text,
            "--budget-tokens",
            "5000",
        ]))
        .expect("config");
        assert_eq!(explicit.loop_config.budget.max_tokens, Some(5_000));
        assert_eq!(explicit.loop_config.budget.token_ceiling(), Some(5_000));
        assert_eq!(explicit.loop_config.budget.max_model_requests, None);
        assert_eq!(
            explicit.loop_config.budget.max_wall_clock_ms,
            30 * 60 * 1000
        );
        for bad in ["0", "many", "-1"] {
            let error = build_config(&args(&[
                "run",
                "--root",
                &root_text,
                "--budget-tokens",
                bad,
            ]))
            .expect_err("an unusable budget must be refused, not defaulted");
            assert!(error.contains("--budget-tokens"), "{bad}: {error}");
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn the_progress_thresholds_are_configurable_and_validated() {
        let root = scratch("progress-thresholds");
        let root_text = root.display().to_string();
        let plain = build_config(&args(&["run", "--root", &root_text])).expect("config");
        assert_eq!(
            plain.loop_config.progress,
            pet_loop::progress::ProgressLimits::default(),
            "unstated keeps the documented defaults"
        );
        assert_eq!(plain.loop_config.progress.max_repeats, 0);
        assert_eq!(plain.loop_config.progress.max_stall_steps, 0);
        assert_eq!(plain.loop_config.progress.max_consecutive_failures, 0);
        assert_eq!(
            plain.loop_config.progress.repeat_warning_thresholds,
            vec![3, 5, 8]
        );
        assert_eq!(
            plain.loop_config.progress.stall_warning_thresholds,
            vec![12, 24]
        );
        assert_eq!(
            plain.loop_config.progress.failure_warning_thresholds,
            vec![3, 6, 9]
        );

        // Without a stop flag the defaults only warn: repeating far past the old 12
        // ceiling leaves the ledger untriggered.
        let mut ledger =
            pet_loop::progress::ProgressLedger::new(plain.loop_config.progress.clone());
        for count in 1..=15 {
            let reading = ledger.record(&pet_loop::progress::StepOutcome {
                tool_name: "fs.read",
                arguments_digest: "same-args",
                result_digest: "same-result",
                read_only: true,
                effective_progress: false,
                failure: None,
            });
            assert_eq!(reading.triggered, None, "repeat {count} must not hard stop");
        }

        let stated = build_config(&args(&[
            "run",
            "--root",
            &root_text,
            "--progress-repeat-warn",
            "2,4,6",
            "--progress-repeat-stop",
            "10",
            "--progress-stall-warn",
            "8,16",
            "--progress-stall-stop",
            "24",
            "--progress-failure-warn",
            "2,4",
            "--progress-failure-stop",
            "8",
        ]))
        .expect("config");
        let progress = &stated.loop_config.progress;
        assert_eq!(progress.repeat_warning_thresholds, vec![2, 4, 6]);
        assert_eq!(progress.max_repeats, 10);
        assert_eq!(progress.stall_warning_thresholds, vec![8, 16]);
        assert_eq!(progress.max_stall_steps, 24);
        assert_eq!(progress.failure_warning_thresholds, vec![2, 4]);
        assert_eq!(progress.max_consecutive_failures, 8);

        // A stated stop takes effect: the same read repeated 10 times triggers the
        // configured repeat ceiling instead of only warning.
        let mut ledger = pet_loop::progress::ProgressLedger::new(progress.clone());
        let mut last = ledger.reading();
        for _ in 0..10 {
            last = ledger.record(&pet_loop::progress::StepOutcome {
                tool_name: "fs.read",
                arguments_digest: "same-args",
                result_digest: "same-result",
                read_only: true,
                effective_progress: false,
                failure: None,
            });
        }
        assert_eq!(last.max_repeats, 10);
        assert_eq!(
            last.triggered,
            Some(pet_loop::progress::REASON_REPEAT),
            "an explicit stop hard-stops at its configured step"
        );

        let help = help_text();
        assert!(help.contains("--progress-repeat-warn <n,n,...>"), "{help}");
        assert!(help.contains("--progress-failure-stop <n>"), "{help}");
        assert!(
            help.contains("Unstated, the stop flags are disabled"),
            "{help}"
        );
        assert!(help.contains("Warning defaults are repeat 3,5,8"), "{help}");

        for (flag, bad) in [
            ("--progress-repeat-warn", "0,3"),
            ("--progress-repeat-warn", "3,3"),
            ("--progress-repeat-warn", "5,3"),
            ("--progress-repeat-warn", "three"),
            ("--progress-repeat-warn", "3,,5"),
            ("--progress-repeat-warn", ""),
            ("--progress-repeat-stop", "0"),
            ("--progress-repeat-stop", "many"),
            // The default warning list ends at 8, so a stop of 8 is not above it.
            ("--progress-repeat-stop", "8"),
            ("--progress-stall-warn", "12,12"),
            ("--progress-stall-stop", "24"),
            ("--progress-failure-warn", "1,0"),
            ("--progress-failure-stop", "9"),
        ] {
            let error = build_config(&args(&["run", "--root", &root_text, flag, bad]))
                .expect_err("an invalid shape threshold must be refused");
            assert!(
                error.contains(flag) || (flag.contains("stop") && error.contains("last warning")),
                "{flag} {bad:?}: {error}"
            );
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    fn model_config_file(root: &Path) -> String {
        let path = root.join("models.json");
        std::fs::write(
            &path,
            r#"{"models": {"test-model": {"contextWindow": 65536, "maxOutputTokens": 4096}}}"#,
        )
        .expect("model config");
        path.display().to_string()
    }

    /// A one-turn script on disk, for the launches that are about the **scripted** path.
    ///
    /// A11 removed the placeholder turn that used to stand in for a script nobody named, so a
    /// launch that means to run scripted now has to say which script. `Script::new` states the
    /// scripted model's own window (`ScriptedProvider::TEST_LIMITS`), which is what keeps the two
    /// declaration-precedence cases below meaningful: the model is `test-model`, and the script is
    /// the **last** source, so a command-line or product declaration still wins.
    fn script_file(root: &Path) -> String {
        let path = root.join("script.json");
        std::fs::write(
            &path,
            pet_providers::Script::new(vec![pet_providers::ScriptedTurn::text(
                "one scripted turn, never read by these cases",
            )])
            .to_json(),
        )
        .expect("script");
        path.display().to_string()
    }

    #[tokio::test]
    async fn the_command_line_declaration_wins_over_the_product_config() {
        let root = scratch("limits-precedence");
        let parsed = args(&[
            "serve",
            "--root",
            &root.display().to_string(),
            "--model-config",
            &model_config_file(&root),
            "--context-window",
            "32768",
            "--max-output-tokens",
            "2048",
            "--script",
            &script_file(&root),
        ]);
        let product = product_model_config(&parsed).expect("product config");
        let provider = provider_from_args(&parsed, product)
            .await
            .expect("provider");
        assert_eq!(
            provider.model_limits(),
            Some(pet_kernel::ports::ModelLimits::declared(32_768, 2_048).expect("declared"))
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn the_product_config_wins_over_the_scripted_declaration() {
        let root = scratch("limits-product");
        let parsed = args(&[
            "serve",
            "--root",
            &root.display().to_string(),
            "--model-config",
            &model_config_file(&root),
            "--script",
            &script_file(&root),
        ]);
        let product = product_model_config(&parsed).expect("product config");
        let provider = provider_from_args(&parsed, product)
            .await
            .expect("provider");
        assert_eq!(
            provider.model_limits(),
            Some(pet_kernel::ports::ModelLimits::declared(65_536, 4_096).expect("declared"))
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[tokio::test]
    async fn a_scripted_run_without_any_declaration_still_uses_the_scripts_own() {
        // The scripted provider states its own capability (`Script::new`), which is
        // the test affordance; nothing here comes from a default inside the loop.
        let root = scratch("limits-scripted");
        let root_text = root.display().to_string();
        let script = script_file(&root);
        let parsed = args(&["serve", "--root", &root_text, "--script", &script]);
        let provider = provider_from_args(&parsed, None).await.expect("provider");
        assert_eq!(
            provider.model_limits(),
            Some(pet_providers::ScriptedProvider::TEST_LIMITS)
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// AUTO-MODEL Task A: **one number on the command line is a declaration**. `--context-window`
    /// alone starts the model (the ceiling is derived); `--max-output-tokens` alone is accepted
    /// too, because the window may still come from the product config or the endpoint. What is
    /// still refused is nothing at parse time — a model no source gives a window for is refused
    /// by the resolver, with a message about the window.
    #[test]
    fn one_number_on_the_command_line_is_a_declaration() {
        let root = scratch("limits-window-only");
        let base = root.to_str().expect("path").to_string();
        let window_only = args(&["serve", "--root", &base, "--context-window", "32768"]);
        let declared = command_line_declaration(&window_only).expect("a window alone parses");
        assert_eq!(declared.context_window, Some(32_768));
        assert_eq!(declared.max_output_tokens, None);
        let resolved = pet_providers::resolve(
            "m",
            pet_providers::Declarations {
                command_line: declared,
                ..Default::default()
            },
        )
        .expect("a window alone starts the model");
        assert_eq!(
            resolved.limits.max_output_tokens,
            pet_providers::derived_output(32_768)
        );
        assert_eq!(
            resolved.output,
            pet_providers::OutputResolution::DerivedFromWindow
        );

        let output_only = args(&["serve", "--root", &base, "--max-output-tokens", "4096"]);
        let declared = command_line_declaration(&output_only).expect("a ceiling alone parses");
        assert_eq!(declared.max_output_tokens, Some(4_096));
        assert_eq!(declared.context_window, None);
        let _ = std::fs::remove_dir_all(&root);
    }

    // ------------------------------------------------------------------
    // Discovery: one request, made whenever a limit is still unstated
    // ------------------------------------------------------------------

    /// A real loopback `GET /models` endpoint: it answers one canned body per connection and
    /// counts the requests, so a test can assert both what came back and whether anything was
    /// asked at all.
    struct ModelEndpoint {
        base_url: String,
        requests: std::sync::Arc<std::sync::atomic::AtomicUsize>,
        stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
        thread: Option<std::thread::JoinHandle<()>>,
    }

    impl ModelEndpoint {
        fn start(body: serde_json::Value) -> ModelEndpoint {
            use std::io::{Read, Write};
            let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("loopback bind");
            listener.set_nonblocking(true).expect("non-blocking accept");
            let address = listener.local_addr().expect("address");
            let body = serde_json::to_string(&body).expect("body JSON");
            let requests = std::sync::Arc::new(std::sync::atomic::AtomicUsize::new(0));
            let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
            let counted = std::sync::Arc::clone(&requests);
            let stopping = std::sync::Arc::clone(&stop);
            let thread = std::thread::spawn(move || {
                while !stopping.load(std::sync::atomic::Ordering::SeqCst) {
                    let (mut stream, _) = match listener.accept() {
                        Ok(accepted) => accepted,
                        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(std::time::Duration::from_millis(2));
                            continue;
                        }
                        Err(_) => break,
                    };
                    // The listener is non-blocking so the accept loop can see `stop`; the
                    // accepted connection must not inherit that, or a read returns before the
                    // client's bytes arrive and this server answers a request nobody made.
                    let _ = stream.set_nonblocking(false);
                    // Read the request head (a GET has no body), then answer it. One request per
                    // connection is all this build makes.
                    let mut head = Vec::new();
                    let mut chunk = [0u8; 1024];
                    loop {
                        match stream.read(&mut chunk) {
                            Ok(0) => break,
                            Ok(read) => {
                                head.extend_from_slice(&chunk[..read]);
                                if head.windows(4).any(|window| window == b"\r\n\r\n") {
                                    break;
                                }
                            }
                            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                                std::thread::sleep(std::time::Duration::from_millis(1));
                                continue;
                            }
                            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => {
                                continue
                            }
                            Err(_) => break,
                        }
                    }
                    let request_line = String::from_utf8_lossy(&head)
                        .lines()
                        .next()
                        .unwrap_or_default()
                        .to_string();
                    if request_line.is_empty() {
                        // A connection that closed before saying anything is not a request,
                        // and answering it would invent one.
                        continue;
                    }
                    counted.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
                    let payload = if request_line.contains("/models") {
                        body.clone()
                    } else {
                        "{\"error\":\"unexpected path\"}".to_string()
                    };
                    let response = format!(
                        "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\
                         content-length: {}\r\nconnection: close\r\n\r\n{}",
                        payload.len(),
                        payload
                    );
                    let _ = stream.write_all(response.as_bytes());
                    let _ = stream.flush();
                }
            });
            ModelEndpoint {
                base_url: format!("http://{address}/v1"),
                requests,
                stop,
                thread: Some(thread),
            }
        }

        fn requests(&self) -> usize {
            self.requests.load(std::sync::atomic::Ordering::SeqCst)
        }
    }

    impl Drop for ModelEndpoint {
        fn drop(&mut self) {
            self.stop.store(true, std::sync::atomic::Ordering::SeqCst);
            if let Some(thread) = self.thread.take() {
                let _ = thread.join();
            }
        }
    }

    /// A key nothing talks to: the endpoint is loopback and only `GET /models` is served.
    fn openai_args(endpoint: &ModelEndpoint, model: &str, extra: &[&str]) -> Args {
        let key_env = format!(
            "PET_HARNESS_LOOPBACK_KEY_{}",
            endpoint
                .base_url
                .rsplit(':')
                .next()
                .unwrap_or("0")
                .trim_end_matches("/v1")
        );
        std::env::set_var(&key_env, "loopback-key-not-a-real-one");
        let base = endpoint.base_url.clone();
        let mut items: Vec<String> = vec![
            "serve".to_string(),
            "--provider".to_string(),
            "openai".to_string(),
            "--model".to_string(),
            model.to_string(),
            "--base-url".to_string(),
            base,
            "--api-key-env".to_string(),
            key_env,
        ];
        items.extend(extra.iter().map(|item| item.to_string()));
        parse_args(items).expect("args")
    }

    /// The case the review found: a window is stated, the ceiling is not, and the endpoint knows
    /// a **lower** ceiling than this build derives. The endpoint's own number is a fact and the
    /// derived one is a guess, so the request must be made and the fact must win. The stated
    /// window still wins over the endpoint's (a stated value is never overridden).
    #[tokio::test]
    async fn a_stated_window_still_asks_the_endpoint_for_its_lower_ceiling() {
        let endpoint = ModelEndpoint::start(serde_json::json!({
            "data": [{
                "id": "loopback-model",
                "context_length": 200_000,
                "top_provider": {"max_completion_tokens": 4_096}
            }]
        }));
        let parsed = openai_args(&endpoint, "loopback-model", &["--context-window", "131072"]);
        let provider = provider_from_args(&parsed, None)
            .await
            .expect("a window alone starts the model");
        assert_eq!(endpoint.requests(), 1, "the ceiling was unstated: ask once");
        let limits = provider.model_limits().expect("declared limits");
        assert_eq!(
            limits.context_window, 131_072,
            "the operator's window is never overridden by the endpoint's"
        );
        assert_eq!(
            limits.max_output_tokens,
            4_096,
            "the endpoint's own ceiling beats the derived one ({})",
            pet_providers::derived_output(131_072)
        );
    }

    /// The other half of the same rule: the endpoint states no ceiling, so the derived one
    /// stands. Asking was still worth it — that is how the first test's fact was found.
    #[tokio::test]
    async fn an_endpoint_without_a_ceiling_leaves_the_derived_one() {
        let endpoint = ModelEndpoint::start(serde_json::json!({
            "data": [{"id": "loopback-model", "context_length": 200_000}]
        }));
        let parsed = openai_args(&endpoint, "loopback-model", &["--context-window", "200000"]);
        let provider = provider_from_args(&parsed, None).await.expect("provider");
        assert_eq!(endpoint.requests(), 1);
        let limits = provider.model_limits().expect("declared limits");
        assert_eq!(limits.context_window, 200_000);
        assert_eq!(
            limits.max_output_tokens,
            pet_providers::derived_output(200_000),
            "nothing stated a ceiling, so the derived share stands"
        );
    }

    /// Both numbers stated by the operator: there is nothing to fill, so **no request at all**.
    /// The run must not spend a round trip on an endpoint that cannot tell it anything it needs.
    #[tokio::test]
    async fn both_numbers_stated_makes_no_discovery_request() {
        let endpoint = ModelEndpoint::start(serde_json::json!({
            "data": [{"id": "loopback-model", "context_length": 200_000,
                      "top_provider": {"max_completion_tokens": 1_024}}]
        }));
        let parsed = openai_args(
            &endpoint,
            "loopback-model",
            &["--context-window", "131072", "--max-output-tokens", "4096"],
        );
        let provider = provider_from_args(&parsed, None).await.expect("provider");
        assert_eq!(
            endpoint.requests(),
            0,
            "both limits are stated: a discovery request would buy nothing"
        );
        let limits = provider.model_limits().expect("declared limits");
        assert_eq!(limits.context_window, 131_072);
        assert_eq!(
            limits.max_output_tokens, 4_096,
            "the stated ceiling stands, and the endpoint's lower one was never looked at"
        );
    }

    /// A window nobody states is still discovered — the behaviour that existed before, unchanged.
    #[tokio::test]
    async fn a_window_nobody_states_is_still_discovered() {
        let endpoint = ModelEndpoint::start(serde_json::json!({
            "data": [{"id": "loopback-model", "context_length": 65_536,
                      "top_provider": {"max_completion_tokens": 8_192}}]
        }));
        let parsed = openai_args(&endpoint, "loopback-model", &[]);
        let provider = provider_from_args(&parsed, None)
            .await
            .expect("the endpoint declared the model");
        assert_eq!(endpoint.requests(), 1);
        let limits = provider.model_limits().expect("declared limits");
        assert_eq!(limits.context_window, 65_536, "the endpoint's window");
        assert_eq!(limits.max_output_tokens, 8_192, "the endpoint's ceiling");
    }

    /// A product config that states only the window declares the window: the ceiling is derived
    /// by the resolver, so the model is startable from that entry alone (AUTO-MODEL Task A).
    #[test]
    fn a_model_config_that_declares_only_the_window_declares_the_window() {
        let root = scratch("limits-half-product");
        let path = root.join("models.json");
        std::fs::write(
            &path,
            r#"{"models": {"test-model": {"contextWindow": 65536}}}"#,
        )
        .expect("model config");
        let config = product_model_config(&args(&[
            "serve",
            "--root",
            &root.display().to_string(),
            "--model-config",
            &path.display().to_string(),
        ]))
        .expect("config reads")
        .expect("config present");
        let declared = config.declaration("test-model");
        assert_eq!(declared.context_window, Some(65_536));
        assert_eq!(declared.max_output_tokens, None, "nothing states a ceiling");
        let resolved = pet_providers::resolve(
            "test-model",
            pet_providers::Declarations {
                product: declared,
                ..Default::default()
            },
        )
        .expect("a window alone starts the model");
        assert_eq!(resolved.limits.context_window, 65_536);
        assert_eq!(
            resolved.output,
            pet_providers::OutputResolution::DerivedFromWindow
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    /// Retention is advertised in `hello` and enforced by the store, so a service must be
    /// able to state it — otherwise the advertised number could only ever be the default
    /// and no run could observe the bound (D4.5-A7).
    #[test]
    fn the_retention_window_is_configurable() {
        let root = std::env::temp_dir().join(format!(
            "pet-retention-flag-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let plain =
            build_config(&args(&["serve", "--root", &root.display().to_string()])).expect("config");
        assert_eq!(plain.limits.retention_events, 10_000);
        let stated = build_config(&args(&[
            "serve",
            "--root",
            &root.display().to_string(),
            "--retention-events",
            "200",
        ]))
        .expect("config");
        assert_eq!(stated.limits.retention_events, 200);
        for bad in ["0", "lots"] {
            let error = build_config(&args(&[
                "serve",
                "--root",
                &root.display().to_string(),
                "--retention-events",
                bad,
            ]))
            .expect_err("an unusable window must be refused, not defaulted");
            assert!(error.contains("--retention-events"), "{bad}: {error}");
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    /// A6: one declaration, one read, three commands.
    ///
    /// `skills`, `mcp` and the turn's own tool table each read `PET_HARNESS_HOST_TOOLS`
    /// separately, and only the two turn paths appended this build's document worker — so one
    /// launch could be described three different ways. These are the properties that make "one
    /// declaration" true, including the edge where the text is unreadable.
    #[test]
    fn the_host_declaration_is_merged_once_and_unreadable_text_is_never_replaced() {
        // Absent and blank text say the same thing — "the host declared nothing" — and the
        // answer is still this build's own document worker: a deployment with no product host
        // keeps the killable backend it ships with (W14-D3).
        let self_only = launch_declaration(None).expect("this build always declares its worker");
        let blank = launch_declaration(Some("   "));
        assert_eq!(
            blank.as_deref(),
            Some(self_only.as_str()),
            "blank text is silence, not a declaration"
        );
        let parsed = pet_tools::HostTools::parse(Some(self_only.as_str()));
        assert_eq!(parsed.document_workers.len(), 1);
        assert_eq!(parsed.document_workers[0].command[1], "document-worker");
        assert!(parsed.web_search.is_none());
        assert!(parsed.mcp.is_none());
        assert!(parsed.document_worker_problem.is_none());

        // The host's worker stays **first**: it can render and OCR, and the tool takes the
        // first worker that claims the format.
        let host = r#"{"documentWorker": {"command": ["C:/host/qtpdf-worker.exe", "--stdio"]},
            "skills": {"roots": ["C:/skills"]}}"#;
        let merged = launch_declaration(Some(host)).expect("merged");
        let parsed = pet_tools::HostTools::parse(Some(merged.as_str()));
        assert_eq!(parsed.document_workers.len(), 2);
        assert_eq!(
            parsed.document_workers[0].command[0],
            "C:/host/qtpdf-worker.exe"
        );
        assert_eq!(parsed.document_workers[1].command[1], "document-worker");
        assert_eq!(parsed.skills_roots.len(), 1);
        assert!(parsed.document_worker_problem.is_none());

        // Text this build cannot parse is handed back **unchanged**: the merge must not
        // manufacture a declaration over bytes it could not read. `HostTools::parse` — still
        // the one reader — is what reports it and takes nothing.
        let broken = r#"{"webSearch": {"backend": "#;
        let passed = launch_declaration(Some(broken)).expect("unreadable text is not dropped");
        assert_eq!(passed, broken);
        let parsed = pet_tools::HostTools::parse(Some(passed.as_str()));
        assert!(parsed.web_search.is_none());
        assert!(parsed.skills_roots.is_empty());
        assert!(parsed.mcp.is_none());
        assert!(parsed.document_workers.is_empty());
        assert!(parsed.skills_problem.is_some());
        assert!(parsed.mcp_problem.is_some());
        assert!(parsed.document_worker_problem.is_some());
    }

    /// V8 for `PET_HARNESS_HOST_TOOLS`, V9's production half for
    /// `PET_HARNESS_DISABLED_CAPABILITIES`: one read per launch variable.
    ///
    /// A second `std::env::var` call is a second answer to the same launch question — which is
    /// how the audited build ended up reading the host declaration three times and letting the
    /// policy constructor read the switches. Comments and the constants' names may appear
    /// anywhere; a *call* may not.
    #[test]
    fn each_launch_variable_is_read_in_exactly_one_place() {
        let source = include_str!("main.rs");
        // Assembled at run time so this test's own source is not one of the hits it counts.
        for needle in [
            ["std::env::var", "(pet_tools::HOST_TOOLS_ENV)"].concat(),
            [
                "std::env::var",
                "(pet_permission::DISABLED_CAPABILITIES_ENV)",
            ]
            .concat(),
        ] {
            let hits = source.matches(needle.as_str()).count();
            assert_eq!(
                hits, 1,
                "{needle} is read {hits} times, expected exactly once"
            );
        }
    }

    /// `reason-codes` 必须导出 kernel 码表本身，不是抄一份。
    ///
    /// 抄的那份只会朝一个方向漂：产品认识一个这个 build 从不写的码，或者反过来——
    /// 两种在界面上都表现成"状态未知 · 没有可识别的结论"。
    #[test]
    fn the_reason_code_export_is_the_kernel_registry_itself() {
        let registry = reason_code_registry();
        assert_eq!(registry["schema"], "pet-harness.reason-codes/1");
        let terminals = registry["terminals"].as_object().expect("terminals object");
        let expected = [
            ("completed", pet_kernel::event::REASON_CODES_COMPLETED),
            (
                "delivered_unverified",
                pet_kernel::event::REASON_CODES_DELIVERED_UNVERIFIED,
            ),
            ("failed", pet_kernel::event::REASON_CODES_FAILED),
            ("cancelled", pet_kernel::event::REASON_CODES_CANCELLED),
            ("budget", pet_kernel::event::REASON_CODES_BUDGET),
        ];
        assert_eq!(terminals.len(), expected.len(), "{terminals:?}");
        for (terminal, codes) in expected {
            let listed: Vec<&str> = terminals[terminal]
                .as_array()
                .unwrap_or_else(|| panic!("{terminal} 不是数组"))
                .iter()
                .map(|code| code.as_str().expect("code string"))
                .collect();
            assert_eq!(listed, codes.to_vec(), "{terminal} 与 kernel 码表不一致");
        }
    }

    /// 导出要能被外部读者直接用：每个码是小写蛇形、五个终态都在、命令返回 0。
    #[test]
    fn the_reason_code_export_reads_as_machine_input() {
        let registry = reason_code_registry();
        let terminals = registry["terminals"].as_object().expect("terminals object");
        let mut seen = std::collections::BTreeSet::new();
        for (terminal, listed) in terminals {
            let listed = listed
                .as_array()
                .unwrap_or_else(|| panic!("{terminal} 不是数组"));
            assert!(!listed.is_empty(), "{terminal} 不能是空表");
            for code in listed {
                let code = code.as_str().expect("code string");
                assert!(
                    !code.is_empty()
                        && code
                            .chars()
                            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_'),
                    "{terminal}: {code:?} 不是小写蛇形码"
                );
                seen.insert(code);
            }
        }
        // 常量引用必须真的展开：`stream_idle_timeout` 曾从码表里漏掉过一次。
        assert!(seen.contains("stream_idle_timeout"), "{seen:?}");
        assert_eq!(reason_codes().expect("export"), 0);
        assert!(help_text().contains("pet-harness reason-codes"));
    }
}
