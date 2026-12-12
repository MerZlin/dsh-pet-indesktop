"""One cheap call that proves an arm's routing before the fixed matrix spends anything.

C0 left endpoint identity as an explicit first-call observation: the manifest says which
routing string each role uses, but a string that parses is not a string that reaches the
intended host with the intended model id. This probe answers exactly that, and nothing else:

* it sends a two-word prompt with a tiny output cap, so a wrong route costs almost nothing;
* it prints the model the endpoint *reported*, the host the process was pointed at, the
  usage fields the ledger will need, and the latency;
* it never touches a credential itself — the key arrives in the child's environment from
  `eval/tools/provider_env.py`, and no value is printed, stored or put in argv;
* it writes no request body and no response text, only counts and identifiers.

Exit codes: `0` the arm answered with the expected model; `1` it answered but reported a
different model (a real mismatch, to be reported rather than papered over); `2` it could not
run (missing env, import failure).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="one tiny call to prove an arm's routing")
    parser.add_argument("--model", required=True, help="the litellm routing string to call")
    parser.add_argument("--expect-model", default=None,
                        help="the model id the endpoint should report back")
    parser.add_argument("--max-tokens", type=int, default=8)
    args = parser.parse_args(argv)

    try:
        import litellm
    except Exception as error:  # noqa: BLE001
        print(f"smoke: litellm is not importable here ({type(error).__name__})",
              file=sys.stderr)
        return 2

    started = time.monotonic()
    try:
        response = litellm.completion(
            model=args.model,
            messages=[{"role": "user", "content": "Reply with the single word: ok"}],
            max_tokens=args.max_tokens,
            temperature=0,
        )
    except Exception as error:  # noqa: BLE001 - any failure is an infrastructure fact
        print(f"smoke: {args.model} failed: {type(error).__name__}: {str(error)[:300]}",
              file=sys.stderr)
        return 2
    latency = round(time.monotonic() - started, 3)

    usage = getattr(response, "usage", None)
    fields = {}
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = getattr(usage, name, None) if usage else None
        fields[name] = value
    details = getattr(usage, "prompt_tokens_details", None) if usage else None
    fields["cached_tokens"] = getattr(details, "cached_tokens", None) if details else None
    reported = getattr(response, "model", None)

    payload = {
        "requestedModel": args.model,
        "reportedModel": reported,
        "modelMatches": (reported == args.expect_model) if args.expect_model else None,
        "host": os.environ.get("OPENAI_BASE_URL") or os.environ.get("DEEPSEEK_API_BASE"),
        "usage": fields,
        "latencySeconds": latency,
        "requestId": (getattr(response, "id", None) or getattr(response, "_hidden_params", {})
                      .get("response_id")),
    }
    print(json.dumps(payload, ensure_ascii=False))
    if args.expect_model and reported != args.expect_model:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
