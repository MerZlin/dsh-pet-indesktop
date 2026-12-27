# -*- coding: utf-8 -*-
"""生成**随包的已验证模型目录**（`pet/model_catalog/catalog.json`）。

## 它解决什么

上游（`apps/kimi-code/scripts/update-catalog.mjs`）的做法是：发布期抓 `models.dev/api.json`
→ 剥掉不需要的字段 → 冻结进产物。我们照同一套做，但**只收常用模型**，并把"这条数从哪来"
写进文件本身：来源、版本、摘要缺一样，这个目录就不该存在。

## 三条纪律

1. **只收能核到的**：目录里的每一个数都来自 `models.dev/api.json` 那一条记录的
   `limit.context` / `limit.output` / `tool_call` / `reasoning` / `modalities.input` /
   `reasoning_options`。源里没有的字段一律**不写**（不是 0、不是猜一个"常见值"）。
2. **不收就不猜**：`CURATED` 是**显式清单**（provider + model id）。运行时与构建时都
   不做"按名字前缀推断"——名字猜窗口正是上游被用户点名批评的那件事。
3. **可复现**：同一份 `api.json` + 同一份 `CURATED` ⇒ 逐字节相同的目录（时间戳由
   `--version` 决定，不给就取今天）。`scripts/verify_model_catalog.py` 校验同一个 schema。

## 用法

```
# 先拿到源（只读、无密钥、无计费）
curl -sS --compressed -o /tmp/models.dev.api.json https://models.dev/api.json

python scripts/build_model_catalog.py --from /tmp/models.dev.api.json \
    --out pet/model_catalog/catalog.json --version 2026-11-23

python scripts/verify_model_catalog.py pet/model_catalog/catalog.json
```

`--from` 也接受 `file://`/裸路径；**不支持**联网抓取：抓源是发布前的一次显式动作
（带 `--compressed`、失败不静默），不该藏在构建脚本里。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

#: 目录里收哪些模型：**显式清单**（provider id in models.dev → model id）。
#:
#: 选择口径（写在这里，不写在代码逻辑里）：
#: * 我们的五个服务商预设里可核到的常用模型（DS / GPT 优先覆盖，另加 Anthropic / Gemini）；
#: * 只要**聊天**模型（`modalities.output` 含 text、context > 0、非 deprecated/alpha）；
#: * 名字以 `-latest` / `-preview` 结尾的**保留**：那是供应商自己给的别名，用户会填它。
CURATED: dict[str, tuple[str, ...]] = {
    "deepseek": (
        "deepseek-flash",
        "deepseek-v4-pro",
    ),
    "openai": (
        "gpt-6.3-astra",
        "gpt-6.2-sol",
        "gpt-6.1-sol",
        "gpt-6-sol",
        "gpt-6-luna",
        "gpt-5.5",
        "gpt-5.4",
        "gpt-5.2",
        "gpt-5.4-mini",
        "gpt-4.1",
        "gpt-4.1-mini",
    ),
    "anthropic": (
        "claude-opus-5",
        "claude-sonnet-5",
        "claude-haiku-5-5",
        "claude-sonnet-4-6",
        "claude-opus-4-5",
        "claude-haiku-4-5",
    ),
    "google": (
        "gemini-3.5-flash",
        "gemini-3-flash-preview",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-flash-latest",
        "gemini-pro-latest",
        "gemini-3.1-pro-preview",
    ),
}

SCHEMA = 1
#: 合法的思考档位名（与 `pet/assistant/model_caps.EFFORT_LEVELS`、Rust 侧
#: `ReasoningEffort::parse` 同一组字）。这里只做过滤：目录里写进去的永远是源声明过的值。
EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
SOURCE_ID = "models.dev"
SOURCE_URL = "https://models.dev/api.json"
#: 源里被丢弃的状态：上游 `modelsDev.ts:80-89` 同一条（deprecated / alpha 不当聊天模型）。
DEAD_STATUS = ("deprecated", "alpha")


def _positive(value) -> int | None:
    """→ 正整数，否则 None（0 / 负数 / 非整数 / 布尔一律不算"声明过"）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    return None


def _chat_model(entry) -> bool:
    """这一条是不是**聊天**模型（口径见模块 docstring 第 1 条）。"""
    if not isinstance(entry, dict):
        return False
    if str(entry.get("status") or "") in DEAD_STATUS:
        return False
    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    if _positive(limit.get("context")) is None:
        return False
    modalities = entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
    outputs = modalities.get("output") if isinstance(modalities.get("output"), list) else []
    return "text" in [str(item) for item in outputs]


def _capability(value) -> bool | None:
    """源里的布尔事实 → 三态的真值；源里没有这个键就是 None（不写）。"""
    return value if isinstance(value, bool) else None


def _reasoning_efforts(entry: dict) -> list[str]:
    """源里声明的思考档位（`reasoning_options` 的 effort 项），照顺序去重；没有就是空表。

    Source shape (models.dev): ``"reasoning_options": [{"type": "toggle"},
    {"type": "effort", "values": ["low", "high", "max"]}]``. Only the effort values are
    kept; a model whose source declares only a toggle has no level list to record.
    """
    options = entry.get("reasoning_options")
    if isinstance(options, list):
        for item in options:
            if not isinstance(item, dict):
                continue
            if str(item.get("type") or "").strip().lower() != "effort":
                continue
            values = item.get("values")
            if not isinstance(values, list):
                continue
            levels: list[str] = []
            for value in values:
                if not isinstance(value, str):
                    continue
                text = value.strip().lower()
                if text in EFFORT_LEVELS and text not in levels:
                    levels.append(text)
            if levels:
                return levels
    return []


def record_of(provider: str, model_id: str, entry) -> dict:
    """→ 目录里的一条记录。**只写源里真的有的数**。"""
    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
    modalities = entry.get("modalities") if isinstance(entry.get("modalities"), dict) else {}
    inputs = modalities.get("input") if isinstance(modalities.get("input"), list) else []
    capabilities = {}
    image = _capability("image" in [str(item) for item in inputs] if inputs else None)
    if image is not None:
        capabilities["imageInput"] = image
    for key, source_key in (("toolCalling", "tool_call"), ("thinking", "reasoning")):
        state = _capability(entry.get(source_key))
        if state is not None:
            capabilities[key] = state
    record = {
        "provider": provider,
        "id": model_id,
        #: 供应商自己给的同义 id（本版为空：没有一条是我们核过的，不编）。
        "aliases": [],
        "contextWindow": _positive(limit.get("context")),
        "source": SOURCE_ID,
        "sourceModel": f"{provider}/{model_id}",
    }
    output = _positive(limit.get("output"))
    if output is not None:
        record["maxOutputTokens"] = output
    if capabilities:
        record["capabilities"] = capabilities
    efforts = _reasoning_efforts(entry)
    if efforts:
        record["reasoningEfforts"] = efforts
    return record


def build(api: dict, *, version: str, fetched_at: str = "",
          raw_bytes: int = 0, digest: str = "") -> dict:
    """`models.dev/api.json` 的对象 → 目录对象（纯函数，便于测试）。"""
    if not isinstance(api, dict):
        raise ValueError("源不是对象：models.dev 的 api.json 顶层必须是 provider 表")
    models: list[dict] = []
    missing: list[str] = []
    for provider, wanted in CURATED.items():
        bucket = api.get(provider)
        table = bucket.get("models") if isinstance(bucket, dict) else None
        if not isinstance(table, dict):
            missing.append(f"{provider}（源里没有这个服务商）")
            continue
        for model_id in wanted:
            entry = table.get(model_id)
            if entry is None:
                missing.append(f"{provider}/{model_id}（源里没有这一条）")
                continue
            if not _chat_model(entry):
                missing.append(f"{provider}/{model_id}（不是可用的聊天模型）")
                continue
            models.append(record_of(provider, model_id, entry))
    models.sort(key=lambda row: (row["provider"], row["id"]))
    return {
        "schema": SCHEMA,
        #: 目录版本 = 生成日期（人读的版本号）；摘要才是"内容是哪一份"的回答。
        "catalogVersion": str(version),
        "source": {
            "id": SOURCE_ID,
            "url": SOURCE_URL,
            "fetchedAt": str(fetched_at or ""),
            "bytes": int(raw_bytes),
            "sha256": str(digest),
        },
        "curated": {provider: list(ids) for provider, ids in CURATED.items()},
        "models": models,
        "missing": missing,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成随包的已验证模型目录")
    parser.add_argument("--from", dest="source", required=True,
                        help="models.dev/api.json 的本地路径")
    parser.add_argument("--out", required=True, help="输出目录文件（JSON）")
    parser.add_argument("--version", default="", help="目录版本（默认今天 YYYY-MM-DD）")
    args = parser.parse_args(argv)

    source = Path(args.source)
    try:
        raw = source.read_bytes()
    except OSError as exc:
        print(f"读不到源文件：{exc}", file=sys.stderr)
        return 2
    try:
        api = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        print(f"源文件不是合法 JSON：{exc}", file=sys.stderr)
        return 2
    version = args.version.strip() or date.today().isoformat()
    stamp = date.fromtimestamp(source.stat().st_mtime).isoformat()
    catalog = build(api, version=version, fetched_at=stamp,
                    raw_bytes=len(raw), digest=hashlib.sha256(raw).hexdigest())
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(catalog, ensure_ascii=False, indent=1, sort_keys=False) + "\n",
                   encoding="utf-8")
    print(f"写入 {out}：{len(catalog['models'])} 条模型，"
          f"{len(catalog['missing'])} 条清单未命中")
    for line in catalog["missing"]:
        print(f"  未命中：{line}")
    return 0 if catalog["models"] else 1


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
