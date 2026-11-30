# -*- coding: utf-8 -*-
"""随包的**已验证模型目录**：把"这个模型的窗口/输出/能力"变成可核对的事实（零 Qt）。

## 为什么有这一层

用户原话（`PRODUCT-EXPANSION-REQUEST-2026-11-22.md` 末尾）：正式产品不能长期摆「?」，
顺序是「用户覆盖 → 实时元数据 → **有来源/版本的已验证模型目录** → 参考成熟产品适配 →
极少数私有端点一次性补全」。这一层就是那个目录的读侧。

目录本体是 `pet/model_catalog/catalog.json`（发布期由 `scripts/build_model_catalog.py`
从 `models.dev/api.json` 生成、由 `scripts/verify_model_catalog.py` 校验）。三条纪律：

1. **不按名字猜**：只有 `provider` + `model id` **精确命中**（或命中记录里显式写着的
   `aliases`）才算认识；`:21` 那种"看前缀像 GPT"的路一条都没有。
2. **命不中就是命不中**：返回 ``None``，让上层去走实时元数据/一次性补全，绝不拿
   "常见 128k"顶上。这一点是这份目录存在的意义——编一个窗口比不给窗口更糟。
3. **版本与来源跟着数一起走**：`facts_for` 写出来的每条事实都带 `source: catalog`，
   目录自己带 `catalogVersion` 与源 `sha256`。目录更新只换这两个；**历史回合快照不回写**
   （那是 Task A 的 `ExecSnapshot`，与这里没有写路径）。

目录缺失/读坏也不猜：`state()` 如实说"没有可用目录"，`lookup` 一律返回 ``None``。
"""
from __future__ import annotations

import json
import logging
from functools import lru_cache

log = logging.getLogger(__name__)

#: 目录正文所在包与文件名（随包数据；`--add-data` 见四个 `dsh-pet-standalone-*.spec`）。
PACKAGE = "pet.model_catalog"
FILENAME = "catalog.json"

STATE_OK = "ok"
STATE_MISSING = "missing"
STATE_INVALID = "invalid"

#: 服务商预设名 → 目录里的 provider id（只认我们预设里那五档；自定义不给 id）。
PRESET_PROVIDERS = {
    "deepseek": "deepseek",
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "google",
}
#: 接口地址主机 → provider id（保存过的连接只剩 protocol + baseUrl，没留预设名）。
PROVIDER_HOSTS = {
    "api.deepseek.com": "deepseek",
    "api.openai.com": "openai",
    "api.anthropic.com": "anthropic",
    "generativelanguage.googleapis.com": "google",
}


def provider_for_preset(name) -> str:
    """预设显示名 → provider id；不是预设就空串（**不猜**）。"""
    return PRESET_PROVIDERS.get(str(name or "").strip().casefold(), "")


def provider_for_base_url(url) -> str:
    """接口地址 → provider id（按主机名精确后缀匹配）；认不出就空串。"""
    from urllib.parse import urlparse

    try:
        host = urlparse(str(url or "")).netloc.casefold()
    except ValueError:
        return ""
    if not host:
        return ""
    for domain, provider in PROVIDER_HOSTS.items():
        if host == domain or host.endswith("." + domain):
            return provider
    return ""


def _read_text() -> str:
    """→ 目录文件的正文。开发树与冻结产物走同一条 `importlib.resources`。"""
    from importlib import resources

    return resources.files(PACKAGE).joinpath(FILENAME).read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def _loaded() -> tuple[dict, str]:
    """→ (目录对象, 状态)。读不到/读坏一律**空目录** + 状态，不编内容。"""
    try:
        raw = _read_text()
    except (OSError, ModuleNotFoundError, ValueError) as exc:
        log.warning("模型目录读不到（不猜任何数）：%s (%s)", FILENAME, type(exc).__name__)
        return {}, STATE_MISSING
    try:
        data = json.loads(raw)
    except ValueError:
        log.warning("模型目录不是合法 JSON（不猜任何数）")
        return {}, STATE_INVALID
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        log.warning("模型目录形状不对（不猜任何数）")
        return {}, STATE_INVALID
    return data, STATE_OK


def reset_cache() -> None:
    """测试用：丢掉缓存（改了目录文件之后要重读）。"""
    _loaded.cache_clear()


def state() -> str:
    """→ ``ok`` / ``missing`` / ``invalid``（页面据此说"这一版没有目录"）。"""
    return _loaded()[1]


def version() -> str:
    """→ 目录版本（`catalogVersion`）；没有目录就是空串。"""
    data, _state = _loaded()
    return str(data.get("catalogVersion") or "")


def source() -> dict:
    """→ 目录的来源块（url / 抓取日 / 字节数 / sha256）；没有就给空对象。"""
    data, _state = _loaded()
    block = data.get("source")
    return dict(block) if isinstance(block, dict) else {}


@lru_cache(maxsize=1)
def _index() -> dict:
    """``(provider, model id)`` → 记录。别名也进同一张表（别名是**记录里写着的**）。"""
    data, _state = _loaded()
    table: dict = {}
    for row in data.get("models") or ():
        if not isinstance(row, dict):
            continue
        provider = str(row.get("provider") or "")
        model_id = str(row.get("id") or "")
        if not provider or not model_id:
            continue
        table[(provider, model_id)] = row
        for alias in row.get("aliases") or ():
            alias = str(alias or "")
            if alias:
                table.setdefault((provider, alias), row)
    return table


def lookup(provider, model_id) -> dict | None:
    """→ 目录里这一条（精确 id 或显式别名）；认不出就 ``None``。"""
    key = (str(provider or "").strip().casefold(), str(model_id or "").strip())
    if not key[0] or not key[1]:
        return None
    return _index().get(key)


def facts_for(provider, model_id) -> dict:
    """→ 这一条在**连接文档 facts 形状**下的事实（每条都带 ``source: catalog``）。

    命不中返回空字典：调用方据此去走实时元数据或一次性补全，**不许**自己补一个"常见值"。
    """
    row = lookup(provider, model_id)
    if not row:
        return {}
    facts: dict = {}
    window = row.get("contextWindow")
    if isinstance(window, int) and window > 0:
        facts["contextWindow"] = {"value": window, "source": "catalog"}
    output = row.get("maxOutputTokens")
    if isinstance(output, int) and output > 0:
        facts["maxOutputTokens"] = {"value": output, "source": "catalog"}
    capabilities = row.get("capabilities")
    if isinstance(capabilities, dict):
        for key, value in capabilities.items():
            if isinstance(value, bool):
                facts[key] = {
                    "state": "supported" if value else "unsupported",
                    "source": "catalog",
                }
    return facts


__all__ = [
    "FILENAME",
    "PACKAGE",
    "PRESET_PROVIDERS",
    "PROVIDER_HOSTS",
    "STATE_INVALID",
    "STATE_MISSING",
    "STATE_OK",
    "facts_for",
    "lookup",
    "provider_for_base_url",
    "provider_for_preset",
    "reset_cache",
    "source",
    "state",
    "version",
]
