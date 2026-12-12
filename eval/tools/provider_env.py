"""Hand one provider's credential to a child process, and to nothing else.

`eval run` never reads a key: a profile names an environment variable
(`credentialEnv`) and the value travels in the child's environment. Something has to put
it there, and that something is this launcher -- the only file in this tree that touches
the value at all.

Three rules, all enforced here rather than trusted:

* **The value is never printed, never written, never in an exception.** The plan this
  prints carries the provider, the endpoint's host, the model id, the environment
  variable's *name* and `secretPresent: true|false`. There is no code path that renders
  the key.
* **Read from the public configuration, not from a copy.** The provider block and the
  model's entry come out of the same `config.toml` the user's own CLI reads
  (`~/.kimi-code/config.toml` by default). No key is copied into this tree, and `--check`
  writes nothing at all.
* **The profile and the configuration must agree.** With `--profile`, the profile's model,
  credential variable name and endpoint host are compared with the configuration's; a
  disagreement is a refusal, because a run whose profile names `api.deepseek.com` while
  the key came from another provider would spend the wrong account's budget.

    python eval/tools/provider_env.py --profile gpt-sol \\
        --provider-key gpt --model-id gpt-6.2-sol --env-name PET_EVAL_GPT_SOL_KEY \\
        -- python -m eval.cli run --suite real-smoke-pass --profile gpt-sol ...

    python eval/tools/provider_env.py --profile gpt-sol --provider-key gpt \\
        --model-id gpt-6.2-sol --env-name PET_EVAL_GPT_SOL_KEY --check

Exit codes: the child's own code; `2` when the configuration cannot be used as asked (the
child never starts); `127` when no command was given and `--check` was not passed.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

import tomllib

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

DEFAULT_CONFIG = Path.home() / ".kimi-code" / "config.toml"


class Refusal(RuntimeError):
    """The configuration cannot be used as asked. Never a verdict about a run."""


def _text(value) -> str:
    return str(value or "").strip()


def _host(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme else ""


def resolve(config_path: Path, provider_key: str, model_id: str, env_name: str) -> dict:
    """The plan for one provider/model, from the public configuration.

    The credential is read here and returned only to the caller that puts it into a
    child's environment; `facts()` is what may be printed.
    """
    try:
        document = tomllib.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        # `ValueError` from tomllib quotes the offending line of the file; only its class
        # and the path are reported, because that line could be an api_key line.
        raise Refusal(f"{config_path} is not readable TOML ({type(error).__name__})") from None
    providers = document.get("providers") or {}
    provider = providers.get(provider_key)
    if not isinstance(provider, dict):
        raise Refusal(f"{config_path} has no [providers.{provider_key}] block")
    base_url = _text(provider.get("base_url"))
    if not base_url:
        raise Refusal(f"[providers.{provider_key}] declares no base_url")
    secret = _text(provider.get("api_key"))
    models = document.get("models") or {}
    entry = models.get(f"{provider_key}/{model_id}")
    if not isinstance(entry, dict):
        raise Refusal(f"{config_path} has no [[models.\"{provider_key}/{model_id}\"]] entry")
    declared_model = _text(entry.get("model")) or model_id
    if declared_model != model_id:
        raise Refusal(f"[[models.\"{provider_key}/{model_id}\"]] declares model "
                      f"{declared_model!r}, so the id and the entry disagree")
    return {"configPath": str(config_path), "providerKey": provider_key,
            "providerType": _text(provider.get("type")), "baseUrl": base_url,
            "host": _host(base_url), "model": model_id,
            "contextWindow": entry.get("max_context_size"),
            "envName": env_name, "secret": secret}


def compare_profile(plan: dict, profile_ref: str) -> dict:
    """What the profile and the configuration say, and whether they agree.

    Reuses `eval.profile` rather than re-reading the file, so a profile this tree would
    refuse is refused here too, for the same reason.
    """
    from eval import profile as profile_module

    profile = profile_module.load_profile(profile_ref)
    rows = [
        ("model", profile.model, plan["model"]),
        ("credentialEnv", profile.credential_env, plan["envName"]),
        ("endpointHost", _host(profile.base_url or ""), plan["host"]),
    ]
    disagreeing = [{"field": field, "profile": left, "config": right}
                   for field, left, right in rows if left != right]
    if disagreeing:
        raise Refusal("the profile and the configuration disagree: "
                      + "; ".join(f"{row['field']}: profile={row['profile']!r} "
                                  f"config={row['config']!r}" for row in disagreeing))
    return {"profileId": profile.profile_id, "profilePath": str(profile.path),
            "endpointMode": profile.endpoint_mode,
            "endpointHost": _host(profile.base_url or ""),
            "model": profile.model, "credentialEnv": profile.credential_env}


def facts(plan: dict) -> dict:
    """The plan as it may be printed: names and hosts, never the credential."""
    return {key: plan[key] for key in ("configPath", "providerKey", "providerType",
                                       "host", "model", "contextWindow", "envName")} | {
        "secretPresent": bool(plan["secret"])}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="put one provider's credential in a "
                                                 "child's environment, and nowhere else")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG))
    parser.add_argument("--provider-key", required=True,
                        help="the [providers.<key>] block to read (e.g. gpt, ds)")
    parser.add_argument("--model-id", required=True,
                        help="the model id, as the provider's endpoint expects it")
    parser.add_argument("--env-name", required=True,
                        help="the environment variable the profile names in credentialEnv")
    parser.add_argument("--profile", default=None,
                        help="an eval profile whose model/env/host must agree with the config")
    parser.add_argument("--check", action="store_true",
                        help="print the plan and stop; starts nothing, writes nothing")
    parser.add_argument("command", nargs=argparse.REMAINDER,
                        help="-- then the command to run with the credential in its env")
    args = parser.parse_args(argv)
    command = [item for item in args.command if item != "--"]
    try:
        plan = resolve(Path(args.config), args.provider_key, args.model_id, args.env_name)
        if args.profile:
            plan["profile"] = compare_profile(plan, args.profile)
    except Refusal as error:
        print(f"provider_env: {error}", file=sys.stderr)
        return 2
    printed = facts(plan)
    print(json.dumps({"plan": printed, "profile": plan.get("profile")},
                     ensure_ascii=False), file=sys.stderr)
    if args.check:
        return 0 if printed["secretPresent"] else 2
    if not command:
        print("provider_env: no command after --", file=sys.stderr)
        return 127
    if not printed["secretPresent"]:
        print(f"provider_env: [providers.{args.provider_key}] carries no api_key",
              file=sys.stderr)
        return 2
    env = dict(os.environ)
    env[plan["envName"]] = plan["secret"]
    env.setdefault("PYTHONIOENCODING", "utf-8")
    completed = subprocess.run(command, cwd=str(REPO_ROOT), env=env)
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
