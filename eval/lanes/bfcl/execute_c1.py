"""Wire this lane's two models into BFCL's own generation path, without touching the frame.

Why an adapter is needed
-----------------------
`bfcl generate --model <m>` resolves `<m>` through `MODEL_CONFIG_MAPPING`, BFCL's catalog of
175 published models. `deepseek-flash` and `gpt-6.2-sol` are not in it, so the official entry
point cannot address them at all. This module fills exactly that gap: it registers one
`ModelConfig` per model, pointing at BFCL's own OpenAI-compatible handler, whose client reads
`OPENAI_API_KEY`/`OPENAI_BASE_URL` from the child environment. Nothing else is replaced —
the prompts, the id selection, the checkers and the score files are still BFCL's.

What it deliberately does not do
--------------------------------
* It does not touch frozen ids, the denominator or the scoring rules. `resolved-ids.json` and
  the official evaluator decide those.
* It does not call models for categories the authorised request ceiling cannot cover. The
  frozen frame's six categories cost far more calls than the entry count suggests — the
  multi-turn and memory cells are multi-call, and the memory prerequisites alone are 109
  assistant turns per model — so this driver runs the single-turn categories and reports the
  rest as blocked with the measured arithmetic.
* It does not hide the mode. `is_fc_model=False` means BFCL scores this as a **prompting**
  run (BFCL lists prompt and FC variants separately), and the report says so.

Exit codes: `0` generation completed for every requested category; `1` a category failed;
`2` could not run as asked (missing package, unknown category, ceiling refusal).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

#: Registry names this driver registers. They are deliberately not the catalog names: a run
#: under a name BFCL knows would silently mean a different model.
#: Mirrors `bench.json::c1.modelRegistry`; a test asserts the two agree, so the per-model gate
#: and the generating driver cannot drift apart.
REGISTRY = {"ds/deepseek-flash": "feiyu-ds-deepseek-flash",
            "gpt-6.2-sol": "feiyu-gpt-6.2-sol"}

#: Provider-side model id and the environment variable carrying that provider's key.
PROVIDER = {"ds/deepseek-flash": {"modelId": "deepseek-flash", "keyEnv": "DEEPSEEK_API_KEY",
                                  "baseEnv": "DEEPSEEK_API_BASE"},
            "gpt-6.2-sol": {"modelId": "gpt-6.2-sol", "keyEnv": "OPENAI_API_KEY",
                            "baseEnv": "OPENAI_BASE_URL"}}

#: Categories whose every entry is a single assistant turn, so one entry costs one request.
#: Measured at C1 prep: m ulti_turn_base 13, multi_turn_miss_func 16 assistant turns for three
#: entries, and memory_kv 3 turns plus 109 prerequisite turns.
SINGLE_TURN = ("simple_python", "multiple", "parallel")

#: Measured assistant turns per model (C1 prep, offline count from the pinned data):
#: multi_turn_base 13, multi_turn_miss_func 16, memory_kv 3 scored + 109 prerequisite turns.
#: They are runnable only under the revised ceiling in bench.json::c1.requestCeiling.
BOUNDED_MULTI_TURN = {"multi_turn_base": 13, "multi_turn_miss_func": 16, "memory_kv": 112}



#: How a lane provider's credential reaches BFCL's OpenAI-compatible handler. BFCL reads
#: `OPENAI_API_KEY`/`OPENAI_BASE_URL`; this lane's providers are named `ds` and `gpt`, so the
#: child process maps its own source variable onto the names BFCL reads. The mapping happens
#: inside this Process (which `provider_env.py` started), never in the parent, never in argv,
#: never in a file: the value arrives as an environment variable already, and is only renamed.
ALIASES = {
    "ds/deepseek-flash": {"from": "DEEPSEEK_API_KEY", "to": "OPENAI_API_KEY",
                          "baseFrom": "DEEPSEEK_API_BASE", "baseTo": "OPENAI_BASE_URL"},
    "gpt-6.2-sol": {"from": "OPENAI_API_KEY", "to": "OPENAI_API_KEY",
                    "baseFrom": "OPENAI_BASE_URL", "baseTo": "OPENAI_BASE_URL"},
}


class CredentialMapError(RuntimeError):
    """The child cannot be given the names BFCL reads. Fail closed, before any request."""


def map_child_environment(model: str, environ=None) -> dict:
    """Rename this lane's provider variables to the ones BFCL reads, in this process only.

    Returns the names that were set and whether each had a value — never the values.
    A missing credential raises: an unauthenticated client would fail later, after the
    request ceiling had already been accounted for.
    """
    environ = os.environ if environ is None else environ
    spec = ALIASES.get(model)
    if spec is None:
        raise CredentialMapError(f"{model!r} has no declared credential mapping")
    secret = environ.get(spec["from"])
    if not secret:
        raise CredentialMapError(
            f"{spec['from']} is not in this process's environment; the key is injected by "
            "eval/tools/provider_env.py and is never read by this module")
    environ[spec["to"]] = secret
    if spec["to"] != spec["from"]:
        environ.pop(spec["from"], None)
    base = environ.get(spec["baseFrom"])
    if base:
        environ[spec["baseTo"]] = base
        if spec["baseTo"] != spec["baseFrom"]:
            environ.pop(spec["baseFrom"], None)
    return {"credentialVar": spec["to"], "credentialPresent": True,
            "baseVar": spec["baseTo"] if base else None, "basePresent": bool(base)}


class AdapterError(RuntimeError):
    """The driver cannot run as asked. Never a verdict about a model."""


def register(models, *, is_fc_model: bool = False) -> dict:
    """Insert one ModelConfig per model into BFCL's catalog; returns what was registered."""
    from bfcl_eval.constants.model_config import MODEL_CONFIG_MAPPING, ModelConfig
    from bfcl_eval.model_handler.api_inference.openai_completion import (
        OpenAICompletionsHandler,
    )

    registered = {}
    for model in models:
        if model not in REGISTRY:
            raise AdapterError(f"{model!r} is not one of this lane's declared models "
                               f"({sorted(REGISTRY)})")
        registry_name = REGISTRY[model]
        provider = PROVIDER[model]
        MODEL_CONFIG_MAPPING[registry_name] = ModelConfig(
            model_name=provider["modelId"],
            display_name=f"{model} via eval/lanes/bfcl/execute_c1.py",
            url="local adapter, see eval/lanes/bfcl/README.md",
            org="feiyu",
            license="n/a",
            model_handler=OpenAICompletionsHandler,
            input_price=None,
            output_price=None,
            is_fc_model=is_fc_model,
        )
        registered[model] = {"registryName": registry_name,
                             "modelId": provider["modelId"],
                             "keyEnv": provider["keyEnv"], "baseEnv": provider["baseEnv"],
                             "isFcModel": is_fc_model}
    return registered


def run_generation(project_root: Path, model: str, categories, result_dir: Path) -> dict:
    """Call BFCL's own generation entry point for one model over `categories`.

    `--run-ids` semantics are used on purpose: with the id file present, BFCL takes both the
    categories and the entry ids from it, which is the whole binding.
    """
    from bfcl_eval import _llm_response_generation as generation

    args = SimpleNamespace(
        model=[REGISTRY[model]],
        test_category=list(categories),
        temperature=0.001,
        include_input_log=False,
        exclude_state_log=False,
        num_gpus=1,
        num_threads=1,
        gpu_memory_utilization=0.9,
        backend="sglang",
        skip_server_setup=False,
        local_model_path=None,
        result_dir=result_dir,
        allow_overwrite=True,
        run_ids=True,
        enable_lora=False,
        max_lora_rank=None,
        lora_modules=None,
    )
    previous = os.environ.get("BFCL_PROJECT_ROOT")
    os.environ["BFCL_PROJECT_ROOT"] = str(project_root)
    try:
        generation.main(args)
    finally:
        if previous is None:
            os.environ.pop("BFCL_PROJECT_ROOT", None)
        else:
            os.environ["BFCL_PROJECT_ROOT"] = previous
    return {"model": model, "registryName": REGISTRY[model], "categories": list(categories),
            "resultDir": str(result_dir)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="run this lane's two models through BFCL's own generation path")
    parser.add_argument("--project-root", required=True,
                        help="BFCL_PROJECT_ROOT for this run: id file, result and score dirs")
    parser.add_argument("--model", action="append", required=True,
                        help="a lane model id from resolved-ids/bench.json (repeatable)")
    parser.add_argument("--categories", default=",".join(SINGLE_TURN),
                        help="comma-separated; defaults to the single-turn categories only")
    parser.add_argument("--is-fc", action="store_true",
                        help="register as a function-calling model instead of prompting")
    parser.add_argument("--bounded", action="store_true",
                        help="also allow the measured multi-turn/memory categories, under the "
                             "revised ceiling recorded in bench.json::c1.requestCeiling")
    parser.add_argument("--dry-run", action="store_true", help="register and report; no request")
    args = parser.parse_args(argv)

    categories = [c.strip() for c in args.categories.split(",") if c.strip()]
    allowed = set(SINGLE_TURN) | (set(BOUNDED_MULTI_TURN) if args.bounded else set())
    refused = [c for c in categories if c not in allowed]
    if refused:
        print(f"execute-c1: {refused} are not single-turn categories. Their cells cost more "
              "requests than the authorised ceiling covers (measured turn counts are in the "
              "C1 report); run them only with a budget that states the real number.",
              file=sys.stderr)
        return 2
    missing_keys = []
    project_root = Path(args.project_root)
    project_root.mkdir(parents=True, exist_ok=True)
    try:
        registered = register(args.model, is_fc_model=args.is_fc)
    except AdapterError as error:
        print(f"execute-c1: {error}", file=sys.stderr)
        return 2
    except Exception as error:  # noqa: BLE001 - no package means no official path
        print(f"execute-c1: the official bfcl package is not usable here "
              f"({type(error).__name__}: {error})", file=sys.stderr)
        return 2
    mappings = {}
    for model, info in registered.items():
        try:
            mappings[model] = map_child_environment(model)
        except CredentialMapError as error:
            missing_keys.append(str(error))
    if missing_keys:
        print(f"execute-c1: {missing_keys}; keys and base URLs arrive only through "
              "provider_env.py", file=sys.stderr)
        return 2

    print(json.dumps({"projectRoot": str(project_root), "categories": categories,
                      "registered": registered, "credentialMapping": mappings,
                      "dryRun": args.dry_run},
                     ensure_ascii=False, indent=2))
    if args.dry_run:
        return 0

    completed = []
    for model in args.model:
        try:
            completed.append(run_generation(project_root, model, categories,
                                            project_root / "result"))
        except Exception as error:  # noqa: BLE001 - a failed category is a fact to report
            print(f"execute-c1: {model} failed during generation: "
                  f"{type(error).__name__}: {str(error)[:400]}", file=sys.stderr)
            return 1
    print(json.dumps({"generated": completed}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
