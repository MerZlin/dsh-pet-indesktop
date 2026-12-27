# -*- coding: utf-8 -*-
"""W10 的产品侧接线：DeepSeek 的后端**只作为多后端之一**接进来，默认行为一字不改。

三条口径（用户 2026-11-16 定案，违反即作废）：

1. **不许绑定单一 provider**：搜索引擎是既有六个选项里多出来的一个；抓取备选是**独立
   设置项**且默认关；关掉 DeepSeek 之后，tavily / bocha / baidu 等老路径必须与今天逐字节
   一致（下面有专门的「关掉它其他照旧」用例）。
2. **实测坑落进实现**：随机串查询也回 10 条、``rerank_score`` 0.05–0.11 ⇒ 判空必须用分数
   下限，而且「没相关结果」必须与「响应形状不对（解析失败）」分开。
3. **默认一个字节都不加**：没选 DeepSeek、没开抓取备选时，交给 Harness 的**搜索/抓取
   那一半**声明与环境与接线之前完全相同（W14-D3 之后线上还多一个默认就在的本地文档后端，
   它既不是搜索也不是外发，判据统一用 `_without_worker` 把它摘掉再逐键比较）。

先红后绿：本文件的判据在实现落地前是红的（``HARNESS_WEB_SEARCH_BACKENDS`` 里没有
``deepseek``、引擎元组里没有它、抓取备选键不存在）。实现落地后重跑为绿，并做过一次
**变异复核**（把 ``deepseek`` 从声明表里删掉 → 本文件当场红，再改回），
证据见 ``evidence/45/H0-FIX-W10-BACKEND-2026-11-16.md`` §⑤。
"""

from __future__ import annotations

import json

import pytest

from pet.assistant import harness_session as session_mod
from pet.chat import web_search as web_search_mod
from pet.chat.models import (
    WEB_SEARCH_ENGINES, WEB_SEARCH_KEYED_ENGINES, WEB_SEARCH_RESULT_LIMIT, WebSearchSettings,
)
from pet.config import Config

# W14-D3 之后产品**默认**声明文档后端（本地、不联网、不要 Key），所以"搜索/抓取备选
# 这两半一个字节都不加"的判据要先把那一项摘掉再比较——理由与实现只有一份，见
# `tests/test_assistant_harness_host_tools.py::_without_worker`。
from tests.test_assistant_harness_host_tools import _without_worker


def _cfg(tmp_path, web_search=None, **extra):
    cfg = Config(base=tmp_path / "config-root")
    for key, value in extra.items():
        cfg.set(key, value)
    if web_search is not None:
        cfg.data.setdefault("chat", {})["web_search"] = dict(web_search)
    return cfg


def _settings(**overrides) -> WebSearchSettings:
    base = WebSearchSettings(enabled=True, engine="deepseek", api_key="inline-key", max_results=5)
    for key, value in overrides.items():
        setattr(base, key, value)
    return base


# --------------------------------------------------------------- ① 只是多一个选项


def test_deepseek_is_one_more_selectable_engine_not_a_replacement():
    assert "deepseek" in WEB_SEARCH_ENGINES, WEB_SEARCH_ENGINES
    # 既有五个引擎一个不少、顺序不变（下拉顺序与迁移取值都靠它）。
    assert WEB_SEARCH_ENGINES[:5] == ("baidu", "duckduckgo", "bing", "bocha", "tavily")
    assert WEB_SEARCH_ENGINES.index("deepseek") == len(WEB_SEARCH_ENGINES) - 1
    assert "deepseek" in WEB_SEARCH_KEYED_ENGINES
    assert "deepseek" in web_search_mod.ENGINE_LABELS

    # 配置层认这个值（`_choice` 会把不认识的值悄悄落回 baidu——那样开关就白点了）。
    parsed = WebSearchSettings.from_dict({"enabled": True, "engine": "deepseek"})
    assert parsed.engine == "deepseek"


def test_the_deepseek_answer_is_read_with_the_score_floor(monkeypatch):
    calls: list[dict] = []

    def fake_post(url, payload, headers=None, **kwargs):
        calls.append({"url": url, "payload": payload, "headers": headers or {}})
        return {
            "results": [
                {"title": "相关的一页", "url": "https://a.example/x", "summary": "对得上",
                 "rerank_score": 2.21},
                {"title": "无关的一页", "url": "https://b.example/y", "summary": "对不上",
                 "rerank_score": 0.09},
                {"title": "", "site_name": "空标题站", "url": "https://c.example/z",
                 "summary": "标题是空串", "rerank_score": 1.5},
            ]
        }

    monkeypatch.setattr(web_search_mod, "_http_post_json", fake_post)
    results = web_search_mod.search("DeepSeek 应用 API", _settings())

    assert calls and calls[0]["url"] == web_search_mod.DEEPSEEK_SEARCH_ENDPOINT
    assert calls[0]["payload"] == {
        "query": "DeepSeek 应用 API", "count": 5, "need_content": False,
    }, calls[0]["payload"]
    assert calls[0]["headers"]["Authorization"] == "Bearer inline-key"
    assert [item.url for item in results] == ["https://a.example/x", "https://c.example/z"], (
        "低于分数下限的那条不许当结果交出去")
    assert results[1].title == "空标题站", "空 title 回落到 site_name，不留空行"


def test_a_random_string_query_reports_no_results_and_is_not_an_error(monkeypatch):
    # 实测：随机串查询回 200 + 10 条，分数 0.05–0.11。这必须是「没搜到」，不是故障。
    monkeypatch.setattr(
        web_search_mod,
        "_http_post_json",
        lambda *a, **k: {
            "results": [
                {"title": f"junk {index}", "url": f"https://junk.example/{index}",
                 "summary": "无关", "rerank_score": 0.05 + index * 0.006}
                for index in range(10)
            ]
        },
    )
    assert web_search_mod.search("qzxwvjbrm", _settings()) == []


def test_a_malformed_answer_is_an_error_not_zero_results(monkeypatch):
    monkeypatch.setattr(web_search_mod, "_http_post_json", lambda *a, **k: {"nope": 1})
    with pytest.raises(web_search_mod.WebSearchError) as caught:
        web_search_mod.search("任意", _settings())
    assert "results" in str(caught.value)


def test_a_missing_key_is_a_named_error_not_a_silent_empty_search(monkeypatch):
    monkeypatch.setattr(
        web_search_mod, "_http_post_json",
        lambda *a, **k: pytest.fail("没有 key 时不该发请求"),
    )
    settings = _settings(api_key="")
    monkeypatch.setattr(settings, "resolve_api_key", lambda: "")
    with pytest.raises(web_search_mod.WebSearchError) as caught:
        web_search_mod.search("任意", settings)
    assert "API Key" in str(caught.value)


# --------------------------------------------------------------- ② 声明通道


def test_picking_deepseek_declares_it_and_reuses_the_existing_key_variable(tmp_path):
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "deepseek",
                          "api_key": "inline-key-value", "max_results": 6})
    facts = session_mod.web_tool_facts(cfg)
    assert facts.search_state == "启用", facts
    declaration = facts.declaration["webSearch"]
    assert declaration["backend"] == "deepseek", declaration
    assert declaration["endpoint"] == "https://api.deepseek.com/v1/tools/search", declaration
    # 2026-11-30 起条数是**产品固定值**：配置里存的 6 不再被读，声明里给的是产品限值。
    assert declaration["maxResults"] == WEB_SEARCH_RESULT_LIMIT, declaration
    # 复用既有变量名（声明里只写名字，值走环境）。
    assert declaration["apiKeyEnv"] == session_mod.WEB_SEARCH_KEY_ENV, declaration
    env = session_mod.host_tools_env(cfg)
    assert env[session_mod.WEB_SEARCH_KEY_ENV] == "inline-key-value"
    assert "inline-key-value" not in env[session_mod.HOST_TOOLS_ENV], (
        "声明文本可能进诊断，绝不能带密文")


def test_the_other_engines_declare_exactly_what_they_declared_before(tmp_path):
    for engine, endpoint in (
        ("tavily", "https://api.tavily.com/search"),
        ("bocha", "https://api.bochaai.com/v1/web-search"),
    ):
        cfg = _cfg(tmp_path / engine, {"enabled": True, "engine": engine,
                                       "api_key": "k", "max_results": 5})
        env = session_mod.host_tools_env(cfg)
        declaration = _without_worker(json.loads(env[session_mod.HOST_TOOLS_ENV]))
        assert declaration == {
            "webSearch": {"backend": engine, "endpoint": endpoint,
                          "maxResults": 5, "apiKeyEnv": session_mod.WEB_SEARCH_KEY_ENV}
        }, declaration
        assert set(env) == {session_mod.HOST_TOOLS_ENV, session_mod.WEB_SEARCH_KEY_ENV}

    # 抓取式引擎走**宿主桥**（W11-WEBBRIDGE）：它现在也声明，但声明形状与 JSON 后端不同
    # ——`via:"host"` + `hostCommand`、没有 endpoint、没有 apiKeyEnv。
    cfg = _cfg(tmp_path / "baidu", {"enabled": True, "engine": "baidu"})
    host_declaration = json.loads(
        session_mod.host_tools_env(cfg)[session_mod.HOST_TOOLS_ENV])
    assert host_declaration["webSearch"]["backend"] == "baidu", host_declaration
    assert host_declaration["webSearch"]["via"] == "host", host_declaration
    assert "apiKeyEnv" not in host_declaration["webSearch"], host_declaration
    facts = session_mod.web_tool_facts(cfg)
    assert facts.search_state == "启用", facts
    assert "抓取" in facts.search_detail, facts.search_detail


# --------------------------------------------------------------- ③ 抓取备选：默认关


def test_the_fetch_fallback_is_off_by_default_and_adds_nothing_to_the_environment(tmp_path):
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "tavily", "api_key": "k"})
    assert cfg.get("assistant_web_fetch_fallback", None) is False, "出厂值必须是关"
    declaration = session_mod.host_tools_declaration(cfg)
    assert "fetchFallback" not in declaration, declaration
    env = session_mod.host_tools_env(cfg)
    assert set(env) == {session_mod.HOST_TOOLS_ENV, session_mod.WEB_SEARCH_KEY_ENV}

    # 什么都没配时，**搜索/抓取那一半**仍然是空 dict（与接线前逐字节一致）。
    assert _without_worker(session_mod.host_tools_env(_cfg(tmp_path / "bare"))) == {}


def test_turning_the_fetch_fallback_on_declares_it_without_touching_the_search_part(tmp_path):
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "tavily", "api_key": "k"},
               assistant_web_fetch_fallback=True)
    declaration = session_mod.host_tools_declaration(cfg)
    assert declaration["webSearch"] == {
        "backend": "tavily", "endpoint": "https://api.tavily.com/search",
        "maxResults": 5, "apiKeyEnv": session_mod.WEB_SEARCH_KEY_ENV,
    }, declaration
    assert declaration["fetchFallback"] == {
        "backend": "deepseek",
        "endpoint": "https://api.deepseek.com/v1/tools/fetch",
        "apiKeyEnv": session_mod.WEB_SEARCH_KEY_ENV,
    }, declaration

    # 关掉它，同一个配置回落到「只有搜索」——一个开关只改一件事。
    cfg.set("assistant_web_fetch_fallback", False)
    assert "fetchFallback" not in session_mod.host_tools_declaration(cfg)


def test_the_fetch_fallback_needs_a_key_and_says_nothing_when_it_has_none(tmp_path, monkeypatch):
    # 这一格只问「没有 key 时声明不声明」，所以把 provider key 的读点钉成空串：
    # 否则它会读到本机真实配置档里的 key（凭据只该进内存，不该让测试结果依赖它）。
    monkeypatch.setattr(session_mod, "_provider_key", lambda _cfg: "")
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "baidu"},
               assistant_web_fetch_fallback=True)
    # 抓取式引擎走宿主桥（免 Key，所以搜索那一半照旧声明），而抓取备选没有 key 就不许声明
    # ——一个每次调用都失败的备用读取通道不是能力。两件事在同一条环境里必须分开。
    declaration = session_mod.host_tools_declaration(cfg)
    assert declaration["webSearch"]["via"] == "host", declaration
    assert "fetchFallback" not in declaration, declaration
    env = session_mod.host_tools_env(cfg)
    assert set(env) == {session_mod.HOST_TOOLS_ENV}, env


# --------------------------------------------------------------- 渠道同源


def test_the_rust_side_speaks_the_fetch_fallback_backend():
    """抓取备选（`HARNESS_FETCH_FALLBACK`）那个后端名两侧要一致。

    搜索后端的集合一致性只在一个地方判（`tests/test_harness_search_backend_parity.py`
    读 `SearchBackendKind::parse`）：这里再抄一遍 `"{backend}" => Some(...)` 的字符串
    匹配就是第二份真源，而它只认那一种写法。
    """
    from pathlib import Path

    rust = (Path(__file__).resolve().parent.parent.parent / "dsh-pet-4.5" / "worktrees" /
            "harness-4.5" / "crates" / "pet-tools" / "src" / "web.rs")
    if not rust.is_file():
        pytest.skip(f"Harness 源码不在这台机器的预期位置：{rust}")
    source = rust.read_text(encoding="utf-8")
    for backend in session_mod.HARNESS_FETCH_FALLBACK:
        assert f'"{backend}"' in source and "fetchFallback" in (
            rust.parent / "host.rs"
        ).read_text(encoding="utf-8"), "抓取备选的 backend 名两侧要一致"
