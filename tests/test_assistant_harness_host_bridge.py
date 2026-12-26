# -*- coding: utf-8 -*-
"""W11-WEBBRIDGE：默认引擎（`baidu`）在 Harness 里**真能用**的声明面。

依据 `evidence/45/H0-SOL-RULING-2026-11-16.md` ③：

* 默认仍是 `baidu`，`enabled` 出厂仍是 `False`——**不替用户打开搜索**；
* 用户打开搜索之后，抓取式引擎经**宿主桥**（`via:"host"`）交给 Harness，
  与聊天窗里那条路径是同一份实现，不新增外发对象类别；
* 不填任何 Key 也要能声明（这正是本轮最省事的一处"体验优先"：问题不发生）；
* 说不出来的东西不声明：宿主协助进程起不来、引擎两侧都不认——一律不声明 + 一句原因。

与 `tests/test_assistant_harness_host_tools.py` 的分工：那一份钉的是**通道与密钥卫生**
（声明只说变量名、默认不加字节），这一份钉的是**默认引擎的可用性**（C1/C6）与
**其他后端不退化**（C8）。
"""

from __future__ import annotations

import json

import pytest

from pet.config import Config
from pet.assistant import harness_session as session_mod
from pet.assistant import host_services

# 「搜索那一半」的唯一判据来自隔壁那一份：W14-D3 之后产品**默认**声明文档后端
# （本地 QtPdf + 随包 OCR，不联网、不要 Key），而这一族断言的是"搜索/后端声明不许
# 悄悄多出别的东西"。摘除那一项的理由与实现只此一份，见
# `tests/test_assistant_harness_host_tools.py::_without_worker`。
from tests.test_assistant_harness_host_tools import _without_worker


def _cfg(tmp_path, web_search=None, **extra):
    cfg = Config(base=tmp_path / "config-root")
    for key, value in extra.items():
        cfg.set(key, value)
    if web_search is not None:
        cfg.data.setdefault("chat", {})["web_search"] = dict(web_search)
    return cfg


def _declared(cfg):
    env = session_mod.host_tools_env(cfg)
    if not env:
        return None
    return json.loads(env[session_mod.HOST_TOOLS_ENV])


# --------------------------------------------------------------- C1 默认引擎真能用
def test_the_factory_default_engine_declares_a_search_tool_without_any_key(tmp_path):
    """C1：`enabled=true` + `engine=baidu` + **不填任何 Key** ⇒ wire 里有 `web.search`。"""
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "baidu", "api_key": ""})
    facts = session_mod.web_tool_facts(cfg)
    assert facts.search_state == "启用", facts
    declaration = facts.declaration
    assert declaration is not None, facts

    web = declaration["webSearch"]
    assert web["backend"] == "baidu", web
    assert web["via"] == "host", web
    assert web["maxResults"] == 5, web
    assert web["timeoutMs"] == host_services.HOST_SEARCH_TIMEOUT_MS, web
    assert web["hostCommand"] == host_services.helper_argv(), web
    # 抓取式引擎不需要 Key：既不带 Key，也不带"变量名"
    assert "apiKeyEnv" not in web, web
    assert "api_key" not in json.dumps(web), web

    # 这份声明就是子进程环境里那一份（W14-D3 起环境里还多一个默认就在的文档后端：
    # 它不是搜索，摘掉之后逐键相等 = 搜索那一半没有多出别的字节）。
    env = session_mod.host_tools_env(cfg)
    assert set(env) == {session_mod.HOST_TOOLS_ENV}, env
    assert _without_worker(json.loads(env[session_mod.HOST_TOOLS_ENV])) == declaration
    assert facts.search_detail and "抓取" in facts.search_detail, facts.search_detail
    assert "Key" not in facts.search_detail or "不需要" in facts.search_detail, (
        f"默认路径上不存在的状态不许写进说明：{facts.search_detail}")


def test_the_default_path_never_puts_a_provider_key_into_the_child_environment(
        tmp_path, monkeypatch):
    """没配搜索 Key 时**不许**顺手把 provider 的 Key 塞进子进程环境。

    `host_tools_env` 原来在 key 为空时会回落读 provider key（给 DeepSeek 搜索与抓取备选
    用的）。抓取式引擎一个字节都用不到它：一份不需要秘钥的声明旁边多一把秘钥，是
    凭据卫生问题，不是功能问题。
    """
    sentinel = "sk-provider-key-that-must-not-travel"
    monkeypatch.setattr(session_mod, "_provider_key", lambda _cfg: sentinel)
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "baidu", "api_key": ""})
    env = session_mod.host_tools_env(cfg)
    assert session_mod.WEB_SEARCH_KEY_ENV not in env, env.keys()
    assert sentinel not in json.dumps(env), "provider key 不许出现在交给子进程的任何地方"


def test_the_settings_row_now_says_the_default_engine_is_ready(tmp_path):
    """设置页那一行读的是同一份事实：默认引擎不再显示成"不可用"。"""
    from pet.assistant import settings as settings_mod

    cfg = _cfg(tmp_path, {"enabled": True, "engine": "baidu"},
               assistant_harness_engine="pipe")
    rows = {row.name: row for row in settings_mod.capability_inventory(cfg)}
    search = [row for name, row in rows.items() if "联网（搜索）" in name]
    assert len(search) == 1, sorted(rows)
    assert search[0].state == settings_mod.CAPABILITY_ENABLED, search[0]
    assert "baidu" in search[0].detail, search[0].detail
    assert search[0].source, search[0]


# --------------------------------------------------------------- C6 关掉就不声明
def test_turning_search_off_leaves_the_wire_without_the_tool(tmp_path):
    """C6：`enabled=false` ⇒ **搜索那一半**一个字节都不声明。

    W14-D3 之后线上还多了默认就在的本地文档后端（见 `_without_worker`），所以判据改成
    "摘掉它之后为空"——逐键相等仍是真的，只是被声明的能力集合多了一项。
    """
    cfg = _cfg(tmp_path, {"enabled": False, "engine": "baidu"})
    facts = session_mod.web_tool_facts(cfg)
    assert facts.declaration is None, facts
    assert facts.search_state == "已关闭", facts
    assert "web.fetch" in facts.search_detail, "关掉搜索不影响网页读取，要说清楚"
    assert _without_worker(session_mod.host_tools_env(cfg)) == {}


def test_an_engine_neither_side_can_serve_declares_nothing_and_says_why(tmp_path, monkeypatch):
    pkg_root = tmp_path / "pkg"
    bundled_root = pkg_root / "assets" / "skills"
    bundled_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        session_mod, "__file__",
        str(pkg_root / "pet" / "assistant" / "harness_session.py"))
    monkeypatch.setattr(session_mod, "assistant_state_dir", lambda _cfg: tmp_path / "state")
    monkeypatch.setattr(session_mod, "_default_workspace", lambda _cfg: str(tmp_path / "ws"))
    """配置层会把不认识的引擎落回默认值，所以这一格直接喂 `web_tool_facts` 的入参。

    （`chat.web_search.engine` 的清洗把未知值折成 `baidu`——所以"两侧都不认的引擎"只能
    从这个纯层进来；这正好也是它能被机器判定的唯一入口。）
    """

    class _Web:
        enabled = True
        engine = "yandex"
        api_key = ""
        max_results = 5
        api_key_ref = "websearch/api"

        def resolve_api_key(self):
            return ""

    class _Settings:
        web_search = _Web()

    class _Cfg:
        def chat_settings(self):
            return _Settings()

        def get(self, key, default=None):
            return default

    facts = session_mod.web_tool_facts(_Cfg())
    assert facts.declaration is None, facts
    assert facts.search_state == "不可用", facts
    assert "yandex" in facts.search_detail, facts.search_detail
    for name in host_services.HARNESS_WEB_SEARCH_HOST_ENGINES:
        assert name in facts.search_detail, (
            f"拒绝必须点名可选的抓取式引擎：{facts.search_detail}")
    assert _without_worker(session_mod.host_tools_env(_Cfg())) == {}


def test_a_host_helper_that_cannot_be_built_is_reported_as_unavailable(tmp_path, monkeypatch):
    """宿主协助进程起不来 ⇒ 声明不了，也就别声明（否则每次调用都失败）。"""

    def refuse():
        raise host_services.HostServiceUnavailable("这套打包方式里找不到宿主协助进程的入口")

    monkeypatch.setattr(host_services, "helper_argv", refuse)
    cfg = _cfg(tmp_path, {"enabled": True, "engine": "baidu"})
    facts = session_mod.web_tool_facts(cfg)
    assert facts.declaration is None, facts
    assert facts.search_state == "不可用", facts
    assert "入口" in facts.search_detail, facts.search_detail
    assert _without_worker(session_mod.host_tools_env(cfg)) == {}


# --------------------------------------------------------------- C8 其他后端不退化
@pytest.mark.parametrize("engine,endpoint", [
    ("tavily", "https://api.tavily.com/search"),
    ("bocha", "https://api.bochaai.com/v1/web-search"),
    ("deepseek", "https://api.deepseek.com/v1/tools/search"),
])
def test_the_json_backends_declare_exactly_what_they_declared_before(tmp_path, engine, endpoint):
    """C8：JSON API 型后端的声明逐字节不变——补宿主桥不许动它们。

    "逐字节"说的是**搜索那一半**：摘掉默认就在的文档后端之后逐键相等（键多了/少了都红）。
    """
    cfg = _cfg(tmp_path / engine, {"enabled": True, "engine": engine,
                                  "api_key": "inline-key", "max_results": 5})
    env = session_mod.host_tools_env(cfg)
    declaration = _without_worker(json.loads(env[session_mod.HOST_TOOLS_ENV]))
    assert declaration == {
        "webSearch": {"backend": engine, "endpoint": endpoint,
                      "maxResults": 5, "apiKeyEnv": session_mod.WEB_SEARCH_KEY_ENV}
    }, declaration
    assert set(env) == {session_mod.HOST_TOOLS_ENV, session_mod.WEB_SEARCH_KEY_ENV}, env
    assert "via" not in declaration["webSearch"], (
        "JSON 后端走 Rust 原生实现，不许被标成宿主桥")


def test_the_host_bridge_is_not_offered_for_a_keyed_backend(tmp_path):
    """只有**抓取式**引擎才有 `via:"host"`；带 Key 的后端永远走原生实现。"""
    for engine in ("tavily", "bocha", "deepseek"):
        cfg = _cfg(tmp_path / engine, {"enabled": True, "engine": engine, "api_key": "k"})
        declaration = session_mod.host_tools_declaration(cfg)
        assert declaration["webSearch"].get("via") != "host", declaration
        assert engine not in host_services.HARNESS_WEB_SEARCH_HOST_ENGINES


def test_the_engine_list_has_one_source_and_the_session_module_reads_it():
    """`HARNESS_WEB_SEARCH_HOST_ENGINES` 在 `harness_session` 里是**同一个对象**。

    第二份元组会在某次加引擎时只改一处，于是"产品声明了、Rust 不认识"或反过来——两种
    漂移都是静默的。
    """
    assert session_mod.HARNESS_WEB_SEARCH_HOST_ENGINES is (
        host_services.HARNESS_WEB_SEARCH_HOST_ENGINES)


def test_the_rust_side_lists_the_same_host_engines_and_the_same_via_word():
    """两侧的引擎名单与 `via` 字面量必须同源（读 Rust 源码，不复制一份字符串）。

    漂移的后果是静默的：产品声明了 `via:"host"`、Rust 不认识这个引擎名，于是
    "设置里打开了、线上一个工具都没有"——正是这一批要消掉的那种缺失。
    """
    from pathlib import Path

    rust = (Path(__file__).resolve().parent.parent.parent / "dsh-pet-4.5" / "worktrees" /
            "harness-4.5" / "crates" / "pet-tools" / "src" / "host.rs")
    if not rust.is_file():
        pytest.skip(f"Harness 源码不在这台机器的预期位置：{rust}")
    source = rust.read_text(encoding="utf-8")
    joined = " / ".join(host_services.HARNESS_WEB_SEARCH_HOST_ENGINES)
    assert f'pub const HOST_SEARCH_ENGINES: &[&str] = &[{", ".join(repr(e).replace(chr(39), chr(34)) for e in host_services.HARNESS_WEB_SEARCH_HOST_ENGINES)}]' in source, (
        f"Rust 侧的宿主引擎名单与产品不一致（产品：{joined}）")
    assert 'Some("host")' in source, "Rust 侧必须认 via:\"host\" 这个字面量"
