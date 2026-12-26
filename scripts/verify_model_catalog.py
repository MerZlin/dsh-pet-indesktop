# -*- coding: utf-8 -*-
"""校验随包的已验证模型目录（`pet/model_catalog/catalog.json`）——**schema 即真相**。

这个文件回答三件事，缺一条目录就不该被信任：

1. **来源**：每一条记录都写着 `source`，且整个目录写着源 URL、抓取时刻、字节数与
   sha256。没有来源的数字就是编的，编出来的窗口会直接决定"这一轮能用多少上下文"。
2. **版本**：`catalogVersion`（人读）+ 源摘要（机读）。目录更新只换这两样，**不回写**
   任何历史回合快照（快照是那一轮的事实，见 Task A / `ExecSnapshot`）。
3. **形状**：正整数、已知 provider、允许的键。多一个键就说明有人手改过文件。

用法：``python scripts/verify_model_catalog.py [path ...]``（缺省校验随包那一份）。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

SCHEMA = 1
#: 允许出现在目录里的 provider（= 我们服务商预设能对上的那几家）。
KNOWN_PROVIDERS = ("anthropic", "deepseek", "google", "openai")
#: 一条记录允许的键（多余键 = 手改过 / 生成器漂了）。
RECORD_KEYS = frozenset({
    "provider", "id", "aliases", "contextWindow", "maxOutputTokens",
    "capabilities", "reasoningEfforts", "source", "sourceModel",
})
#: 能力只认 `model_caps.CONTRACT_KEYS` 那三个（未知键会让 Harness 直接 Err）。
CAPABILITY_KEYS = frozenset({"imageInput", "toolCalling", "thinking"})
#: 思考档位名（与生成器、`model_caps.EFFORT_LEVELS` 同一组字）。
EFFORT_LEVELS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh", "max"})
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _positive(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def validate(catalog, *, path: str = "") -> list[str]:
    """→ 问题列表（空 = 通过）。纯函数，测试与 CLI 共用同一份判据。"""
    problems: list[str] = []
    where = path or "catalog"
    if not isinstance(catalog, dict):
        return [f"{where}: 顶层不是对象"]
    if catalog.get("schema") != SCHEMA:
        problems.append(f"{where}: schema 必须是 {SCHEMA}")
    version = catalog.get("catalogVersion")
    if not isinstance(version, str) or not _DATE.match(version):
        problems.append(f"{where}: catalogVersion 必须是 YYYY-MM-DD")
    source = catalog.get("source")
    if not isinstance(source, dict):
        problems.append(f"{where}: 缺 source（没有来源的目录不许用）")
    else:
        if not str(source.get("id") or "").strip():
            problems.append(f"{where}: source.id 空着")
        if not str(source.get("url") or "").startswith("https://"):
            problems.append(f"{where}: source.url 必须是 https 地址")
        if not _SHA256.match(str(source.get("sha256") or "")):
            problems.append(f"{where}: source.sha256 必须是 64 位小写十六进制")
        if not _positive(source.get("bytes")):
            problems.append(f"{where}: source.bytes 必须是正整数")
        if not _DATE.match(str(source.get("fetchedAt") or "")):
            problems.append(f"{where}: source.fetchedAt 必须是 YYYY-MM-DD")
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        problems.append(f"{where}: models 必须是非空数组")
        return problems
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(models):
        at = f"{where}.models[{index}]"
        if not isinstance(row, dict):
            problems.append(f"{at}: 不是对象")
            continue
        extra = set(row) - RECORD_KEYS
        if extra:
            problems.append(f"{at}: 多余的键 {sorted(extra)}")
        provider = str(row.get("provider") or "")
        model_id = str(row.get("id") or "").strip()
        if provider not in KNOWN_PROVIDERS:
            problems.append(f"{at}: provider「{provider}」不在 {KNOWN_PROVIDERS}")
        if not model_id:
            problems.append(f"{at}: id 空着")
        if (provider, model_id) in seen:
            problems.append(f"{at}: {provider}/{model_id} 重复")
        seen.add((provider, model_id))
        if not _positive(row.get("contextWindow")):
            problems.append(f"{at}: contextWindow 必须是正整数（没有就别收这一条）")
        if "maxOutputTokens" in row and not _positive(row["maxOutputTokens"]):
            problems.append(f"{at}: maxOutputTokens 写了就必须是正整数")
        aliases = row.get("aliases", [])
        if not isinstance(aliases, list) or any(not isinstance(item, str) for item in aliases):
            problems.append(f"{at}: aliases 必须是字符串数组")
        capabilities = row.get("capabilities", {})
        if not isinstance(capabilities, dict):
            problems.append(f"{at}: capabilities 必须是对象")
        else:
            unknown = set(capabilities) - CAPABILITY_KEYS
            if unknown:
                problems.append(f"{at}: capabilities 里有未知键 {sorted(unknown)}")
            for key, value in capabilities.items():
                if not isinstance(value, bool):
                    problems.append(f"{at}: capabilities.{key} 必须是 true/false")
        if "reasoningEfforts" in row:
            efforts = row["reasoningEfforts"]
            if not isinstance(efforts, list) or not efforts:
                problems.append(f"{at}: reasoningEfforts 必须是非空的档位名数组")
            else:
                if any(not isinstance(item, str) or item not in EFFORT_LEVELS for item in efforts):
                    problems.append(f"{at}: reasoningEfforts 含未知档位名 {efforts}")
                if len(set(efforts)) != len(efforts):
                    problems.append(f"{at}: reasoningEfforts 有重复项 {efforts}")
        if str(row.get("source") or "") != str((source or {}).get("id") or ""):
            problems.append(f"{at}: source 必须与目录的 source.id 一致")
        if not str(row.get("sourceModel") or "").strip():
            problems.append(f"{at}: 缺 sourceModel（说不清这一条从哪来）")
    return problems


def load(path) -> tuple[object, list[str]]:
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"{path}: 读不到（{exc}）"]
    try:
        return json.loads(raw), []
    except ValueError as exc:
        return None, [f"{path}: 不是合法 JSON（{exc}）"]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    root = Path(__file__).resolve().parent.parent
    targets = [Path(item) for item in args] or [
        root / "pet" / "model_catalog" / "catalog.json"]
    failed = False
    for target in targets:
        catalog, problems = load(target)
        if catalog is not None:
            problems = validate(catalog, path=str(target))
        if problems:
            failed = True
            print(f"✗ {target}")
            for line in problems:
                print(f"   {line}")
        else:
            count = len(catalog["models"])
            print(f"✓ {target}：{count} 条模型，版本 {catalog['catalogVersion']}，"
                  f"源摘要 {catalog['source']['sha256'][:12]}…")
    return 1 if failed else 0


if __name__ == "__main__":  # pragma: no cover - CLI
    raise SystemExit(main())
