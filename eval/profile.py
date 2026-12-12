"""Where an `eval run` gets its endpoint, and why it is not allowed to pick one.

`run` spends real money, so it starts from a **profile**: one file that names an adapter,
an endpoint, a model and the name of the environment variable holding the key. Three rules
are enforced here rather than trusted to whoever writes the file:

* **The adapter is passed through.** `profile.provider` is exactly the string the harness
  gets on `--provider`; this module has no favourite and rewrites nothing. A profile
  naming an adapter this build does not have reaches the binary as written, and the
  refusal is the binary's own — on the record, instead of a silent fallback to whatever
  eval happens to like today. That is what "eval is not bound to one provider" means in
  code: adding a second adapter to the build is a new profile file, not an eval change.
* **A credential is a name.** `credentialEnv` must be an environment-variable name and
  nothing else. A profile that carries `apiKey`/`token`/`secret`/`authorization` at any
  depth is refused outright, because a key in a file is a key in git, and the bundle this
  run writes is evidence kept forever.
* **A model's window is declared, never defaulted.** Both `contextWindow` and
  `maxOutputTokens` are stated or neither is: half a declaration is exactly the shape the
  harness refuses, and inventing the other half here would move that decision into a file
  nobody reads.

Profiles live in `eval/profiles/`. Shipping one is a claim that this configuration is
runnable on this machine — the shipped `local-scripted` one says so in its own `notes`,
and its endpoint is a loopback script, which is why the bundles written with it record
`realProviderCalls: 0`.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import pool

PROFILES_DIR = pool.EVAL_ROOT / "profiles"

#: Keys that would put a credential in a file. Matched case-insensitively at any depth.
SECRET_KEYS = ("apikey", "api_key", "key", "token", "secret", "password", "passphrase",
               "authorization", "bearer", "credentialvalue")

#: An environment variable's name, not its value.
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: How the endpoint behind the profile is reached.
ENDPOINT_MODES = ("scripted", "proxy")

#: Capability facts, and the only states each may hold.
CAPABILITY_FACTS = ("imageInput", "toolCalling", "thinking")


class ProfileError(ValueError):
    """The profile cannot be used as written (a refusal, not a verdict)."""


def resolve_ref(ref: str) -> Path:
    """A profile by path, or by bare id inside `eval/profiles/`."""
    text = str(ref or "").strip()
    if not text:
        raise ProfileError("profile-required: no profile was named")
    candidate = Path(text)
    if candidate.suffix == ".json" or candidate.parent != Path("."):
        path = candidate if candidate.is_absolute() else (pool.REPO_ROOT / candidate)
        if not path.is_file():
            raise ProfileError(f"profile-unknown: {path} does not exist")
        return path
    path = PROFILES_DIR / f"{text}.json"
    if not path.is_file():
        known = sorted(item.stem for item in PROFILES_DIR.glob("*.json"))
        raise ProfileError(f"profile-unknown: no profile {text!r} in {PROFILES_DIR}; "
                           f"known: {known}")
    return path


def _find_secret(value, trail="") -> str | None:
    """The first `key: value` pair that looks like a credential, by path."""
    if isinstance(value, dict):
        for key, item in value.items():
            name = str(key)
            here = f"{trail}.{name}" if trail else name
            if name.lower().replace("-", "") in SECRET_KEYS:
                return here
            found = _find_secret(item, here)
            if found:
                return found
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found = _find_secret(item, f"{trail}[{index}]")
            if found:
                return found
    return None


class Profile:
    """One resolved provider profile, with the credential left where it lives."""

    def __init__(self, document: dict, path: Path | None = None) -> None:
        problems = profile_problems(document)
        if problems:
            raise ProfileError("profile-invalid: " + "; ".join(problems))
        self.document = dict(document)
        self.path = Path(path) if path else None
        self.profile_id = str(document["profileId"])
        self.provider = str(document["provider"])
        self.model = str(document["model"])
        self.endpoint_mode = str(document["endpointMode"])
        self.base_url = (document.get("baseUrl") or "").rstrip("/") or None
        self.credential_env = str(document["credentialEnv"])
        self.context_window = (
            int(document["contextWindow"]) if document.get("contextWindow") else None)
        self.max_output_tokens = (
            int(document["maxOutputTokens"]) if document.get("maxOutputTokens") else None)
        self.capabilities = dict(document.get("capabilities") or {})
        self.surface = dict(document.get("surface") or {})

    # -- what the run is handed ----------------------------------------------------
    @property
    def secret_present(self) -> bool:
        """Whether the named variable is set. The value is never read into a record."""
        return bool(os.environ.get(self.credential_env))

    def secret_value(self) -> str | None:
        """The credential, for handing to the child process through its environment.

        The one place the value is touched. It is not logged, not written and not
        returned to a caller that records anything: `record()` does not contain it.
        """
        return os.environ.get(self.credential_env) or None

    def model_config(self) -> dict:
        """The `--model-config` document this profile implies."""
        entry = {}
        if self.context_window is not None:
            entry["contextWindow"] = self.context_window
            entry["maxOutputTokens"] = self.max_output_tokens
        if self.capabilities:
            entry["capabilities"] = dict(self.capabilities)
        return {"models": {self.model: entry}}

    def record(self) -> dict:
        """The profile as a bundle may keep it: names and facts, never a key."""
        return {
            "profileId": self.profile_id,
            "path": str(self.path) if self.path else None,
            "provider": self.provider,
            "model": self.model,
            "endpointMode": self.endpoint_mode,
            "baseUrl": self.base_url,
            "credentialEnv": self.credential_env,
            "secretPresent": self.secret_present,
            "contextWindow": self.context_window,
            "maxOutputTokens": self.max_output_tokens,
            "capabilities": dict(self.capabilities),
            "surface": dict(self.surface),
            "notes": self.document.get("notes"),
        }


def profile_problems(document: dict) -> list:
    """Everything wrong with a profile document, as a list rather than a first failure."""
    problems = []
    if not isinstance(document, dict):
        return ["the profile is not a JSON object"]
    leaked = _find_secret(document)
    if leaked:
        problems.append(
            f"{leaked} would put a credential in the file; name the environment variable "
            "in credentialEnv instead (a key in a file is a key in git)")
    for key in ("profileId", "provider", "model", "endpointMode", "credentialEnv"):
        if not str(document.get(key) or "").strip():
            problems.append(f"{key} is empty")
    mode = document.get("endpointMode")
    if mode and mode not in ENDPOINT_MODES:
        problems.append(f"endpointMode {mode!r} is not one of {list(ENDPOINT_MODES)}")
    if mode == "proxy":
        base = str(document.get("baseUrl") or "")
        if not base:
            problems.append("endpointMode proxy needs baseUrl")
        elif not (base.startswith("http://") or base.startswith("https://")):
            problems.append(f"baseUrl {base!r} is not an http(s) URL")
    env = str(document.get("credentialEnv") or "")
    if env and not ENV_NAME.match(env):
        problems.append(f"credentialEnv {env!r} is not an environment variable name")
    window, output = document.get("contextWindow"), document.get("maxOutputTokens")
    if (window is None) != (output is None):
        problems.append("contextWindow and maxOutputTokens are stated together or not at all")
    for name, value in (("contextWindow", window), ("maxOutputTokens", output)):
        if value is not None and (not isinstance(value, int) or value <= 0):
            problems.append(f"{name} {value!r} is not a positive integer")
    if isinstance(window, int) and isinstance(output, int) and output > window:
        problems.append(f"maxOutputTokens {output} is larger than contextWindow {window}")
    capabilities = document.get("capabilities")
    if capabilities is not None:
        if not isinstance(capabilities, dict):
            problems.append("capabilities is not an object")
        else:
            for name, value in capabilities.items():
                if name not in CAPABILITY_FACTS:
                    problems.append(f"capabilities.{name} is not a known fact")
                if not isinstance(value, bool) and value != "unknown":
                    problems.append(
                        f"capabilities.{name} is {value!r}; use true, false or \"unknown\"")
    return problems


def load_document(document: dict, path: Path | None = None) -> Profile:
    return Profile(document, path=path)


def load_profile(ref: str) -> Profile:
    path = resolve_ref(ref)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ProfileError(f"profile-invalid: {path} is not readable JSON ({error})") from error
    return Profile(document, path=path)
