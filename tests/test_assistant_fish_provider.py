# -*- coding: utf-8 -*-
"""F2 Task 3：**每个已配置角色**的密钥，由产品交给 Harness 子进程。

为什么这是任务而不是"顺手加几个环境变量"：Rust 侧的角色 provider 只从
`PET_HARNESS_CONN_KEY_<digest>` 读 key（`crates/pet-harness/src/provider_factory.rs`
`credential_env_name`），而且**拒绝回退到父连接那把 key**——一条角色写到另一个端点，
却拿着主模型的凭据发出去，那是用户从没给过的授权。所以产品这一侧必须：

1. 为**已配置角色用到的每一条连接**从钥匙串取出各自的 key，注入子进程环境；
2. 变量名与 Rust 是**同一个纯函数**（连接 id 的 digest，不是角色名、不是模型名）；
3. key 的值只出现在子进程环境里：argv / `fishSchool` 文档 / 任务快照 / 日志一个字节都没有；
4. 缺 key 的连接**不给变量**（Rust 因此拒绝那个角色；父进程里同前缀的伪造变量在
   `_child_env` 里按前缀清掉，所以"借父 key"在进程边界上也不成立）；
5. 鱼群文档或角色密钥映射变化 → 与三开关同一类**启动事实换代**：运行中的 child 不热换，
   当前回合结束后的下一回合用新配置；重启后仍只从"当前已提交目录 + 钥匙串"构造。

本文件钉 1–4 与"主模型旧行为不变"；换代语义（第 5 条）住在
`tests/test_assistant_harness_capability_policy.py`（那份文件本来就是"启动事实换代"的守卫）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

import pytest

from pet.assistant import harness_session as session_mod
from pet.config import Config

#: 三条连接各自的钥匙（**不是**真 key，也不会发到任何网络：本文件不起真实 provider）。
MAIN_KEY = "sk-main-fixture-6f1c"
WORK_KEY = "sk-work-fixture-2ab9"
REVIEW_KEY = "sk-review-fixture-31d0"
SECRETS = {
    "provider/main": MAIN_KEY,
    "provider/work": WORK_KEY,
    "provider/review": REVIEW_KEY,
}

#: 与 Rust `credential_env_name` 逐字相同的**金标**：两边各钉一份，谁改了算法另一侧就红。
PINNED_ENV_NAMES = {
    "conn:main": "PET_HARNESS_CONN_KEY_52AA2EC74EC978A5",
    "conn:work": "PET_HARNESS_CONN_KEY_7918B98F7DE440F2",
    "conn:review": "PET_HARNESS_CONN_KEY_5DDF4597FE018F4F",
}


# ---------------------------------------------------------------- 夹具
def _facts():
    return {"contextWindow": {"value": 131072, "source": "user"},
            "maxOutputTokens": {"value": 8192, "source": "user"}}


def _document(*, school: bool = True) -> dict:
    """一份已提交的 `harness.connections` 文档：三条带 key 的连接 + 一条没有 key 的。

    角色覆盖四种形态：主脑（跟 `assistantModelRef` 走）、力工/审核（各自一条连接）、
    自定义（连接没有 `credentialRef`）。
    """
    roles = [
        {"roleId": "coordinator", "name": "主脑肥鱼", "kind": "coordinator",
         "modelRef": None, "enabled": True},
        {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
         "modelRef": {"connectionId": "conn:work", "modelId": "work-model"}, "enabled": True},
        {"roleId": "reviewer", "name": "审核肥鱼", "kind": "reviewer",
         "modelRef": {"connectionId": "conn:review", "modelId": "review-model"}, "enabled": True},
        {"roleId": "custom:nokey", "name": "没钥匙", "kind": "custom",
         "modelRef": {"connectionId": "conn:nokey", "modelId": "nokey-model"}, "enabled": True},
    ]
    return {
        "connections": [
            {"connectionId": "conn:main", "protocol": "openai_chat",
             "baseUrl": "https://main.example.invalid/v1",
             "credentialRef": "provider/main",
             "models": [{"id": "main-model", "facts": _facts()}]},
            {"connectionId": "conn:work", "protocol": "openai_chat",
             "baseUrl": "https://work.example.invalid/v1",
             "credentialRef": "provider/work",
             "models": [{"id": "work-model", "facts": _facts()}]},
            {"connectionId": "conn:review", "protocol": "anthropic_messages",
             "baseUrl": "https://review.example.invalid/v1",
             "credentialRef": "provider/review",
             "models": [{"id": "review-model", "facts": _facts()}]},
            # 没有 `credentialRef`：这条连接**没有任何 key**，它名下的角色必须不可用。
            {"connectionId": "conn:nokey", "protocol": "openai_chat",
             "baseUrl": "https://nokey.example.invalid/v1",
             "models": [{"id": "nokey-model", "facts": _facts()}]},
            # 有凭据条目、但**没有任何角色**引用它：它的 key 不该被塞进子进程。
            {"connectionId": "conn:spare", "protocol": "openai_chat",
             "baseUrl": "https://spare.example.invalid/v1",
             "credentialRef": "provider/work",
             "models": [{"id": "spare-model", "facts": _facts()}]},
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model",
                              "protocol": "openai_chat"},
        "fishSchool": {"enabled": bool(school), "roles": roles},
    }


def _store(tmp_path: Path, document: dict) -> Path:
    """已提交目录（Harness 权威库里那一行）：产品只从这里读角色/连接。"""
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(store / "harness.sqlite3") as database:
        database.execute("CREATE TABLE IF NOT EXISTS config_documents "
                         "(namespace TEXT, document TEXT)")
        database.execute("DELETE FROM config_documents WHERE namespace = ?",
                         ("harness.connections",))
        database.execute("INSERT INTO config_documents VALUES (?, ?)",
                         ("harness.connections", json.dumps(document)))
    return store


@pytest.fixture
def secrets(monkeypatch):
    """钥匙串替身：真实 `SecretStore` 在这台机器上可能没有后端。"""
    from pet.chat import models

    monkeypatch.setattr(models.SecretStore, "get",
                        lambda self, ref: SECRETS.get(str(ref or ""), ""), raising=True)
    monkeypatch.setattr(models.SecretStore, "available", property(lambda self: True),
                        raising=True)
    return dict(SECRETS)


def _config(tmp_path: Path, store: Path) -> Config:
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_root", str(store))
    settings = config.chat_settings()
    settings.active_config.model = "main-model"
    settings.active_config.base_url = "https://main.example.invalid/v1"
    settings.active_config.api_key = ""
    settings.active_config.api_key_ref = "provider/main"
    config.set_chat_settings(settings)
    return config


def _opened_assistant(tmp_path: Path, store: Path, document: dict, *,
                      config: Config | None = None):
    """一个**不起真实进程**的助手：连接工厂把子进程环境原样记下来。"""
    opened: list[dict] = []

    class _FakeClient:
        failure = None
        consumer_busy = False

        def close(self):
            pass

    def factory(*args, **kwargs):
        opened.append(dict(kwargs))
        return _FakeClient()

    config = config or _config(tmp_path, store)
    assistant = session_mod.HarnessAssistant(
        config, engine=session_mod.ENGINE_PIPE, workspace=tmp_path / "workspace",
        client_factory=factory)
    return assistant, opened, config


# ---------------------------------------------------------------- 1. 两个 key → 两个变量名
def test_two_role_connections_export_two_distinct_env_names(tmp_path, secrets):
    """A/B 两条连接各自一把钥匙 ⇒ 两个不同的环境变量名，各带自己的值。"""
    document = _document()
    env = session_mod.role_credential_env(document)

    work_name = session_mod.connection_credential_env_name("conn:work")
    review_name = session_mod.connection_credential_env_name("conn:review")
    assert work_name != review_name, "两条连接派生出了同一个变量名"
    assert env[work_name] == WORK_KEY, env
    assert env[review_name] == REVIEW_KEY, env
    # 主脑跟着 `assistantModelRef` 走：它用的是**主连接**那把 key，但走的是角色这条通道
    # （角色 child 读 `PET_HARNESS_CONN_KEY_*`，不会回头去读 `PROVIDER_KEY_ENV`）。
    assert env[session_mod.connection_credential_env_name("conn:main")] == MAIN_KEY
    # 连接没有 key 时**不给变量**：Rust 工厂据此拒绝那个角色（不回退父 key）。
    assert session_mod.connection_credential_env_name("conn:nokey") not in env, env
    # 自动模式不知道 Harness 会自动选中哪一条连接：每一条带模型的候选连接都要注入
    # （`conn:spare` 虽没有旧角色引用它，仍是自动可选的候选）
    assert session_mod.connection_credential_env_name("conn:spare") in env, env
    # 主模型那条通道是另一件事，不能被写进这份环境
    assert session_mod.PROVIDER_KEY_ENV not in env, env
    assert set(env) == {session_mod.connection_credential_env_name(connection_id)
                        for connection_id in ("conn:main", "conn:work", "conn:review",
                                              "conn:spare")}


def test_the_env_name_is_the_harness_factory_algorithm():
    """"变量名同源"的可判形态：金标字面量（两侧各钉一份）+ 三条性质。"""
    for connection_id, expected in PINNED_ENV_NAMES.items():
        assert session_mod.connection_credential_env_name(connection_id) == expected, (
            f"{connection_id} 派生出的变量名与 Rust `credential_env_name` 不一致")
    # 性质 1：两条不同的连接一定不同名（不是"只要都带前缀"就算同源）
    assert (session_mod.connection_credential_env_name("conn:work")
            != session_mod.connection_credential_env_name("conn:work-2"))
    # 性质 2：合法环境变量名（字母数字下划线），digest 因此不会把标点带进名字
    name = session_mod.connection_credential_env_name("conn:带标点的 id/with:colon")
    assert name.startswith("PET_HARNESS_CONN_KEY_") and name.isupper()
    assert all(character.isalnum() or character == "_" for character in name), name
    # 性质 3：长度固定（前缀 + 8 字节的 16 位 hex），不是把 id 拼进去
    assert len(name) == len("PET_HARNESS_CONN_KEY_") + 16
    assert len(session_mod.connection_credential_env_name("conn:work")) == len(name)


def test_a_role_without_a_key_is_named_and_never_borrows_the_parent_key(tmp_path, secrets):
    """缺 key 的角色：没有变量、被点名，而且**绝不**拿别的连接那把 key 顶上。"""
    document = _document()
    env = session_mod.role_credential_env(document)
    missing = session_mod.roles_without_credentials(document)
    assert ("custom:nokey", "conn:nokey") in missing, missing
    # 缺的那条连接**没有条目**（不是空串、也不是别处的 key）
    assert session_mod.connection_credential_env_name("conn:nokey") not in env, env
    # 力工/审核两条连接拿到的是各自那把——主连接那把 key 没有被当成兜底
    assert env[session_mod.connection_credential_env_name("conn:work")] == WORK_KEY
    assert env[session_mod.connection_credential_env_name("conn:review")] == REVIEW_KEY
    assert MAIN_KEY != WORK_KEY != REVIEW_KEY
    assert [value for value in env.values()].count(MAIN_KEY) == 1, (
        "主连接的 key 只该出现在主连接那一个变量里")


def test_auto_config_without_roles_injects_every_candidate_connection_key(secrets):
    """新契约只有开关：没有 roles[] 也必须给候选连接注入 key（自动调度不读旧角色目录）。"""
    document = _document()
    document["fishSchool"] = {"enabled": True}
    env = session_mod.role_credential_env(document)
    assert env == {
        session_mod.connection_credential_env_name("conn:main"): MAIN_KEY,
        session_mod.connection_credential_env_name("conn:work"): WORK_KEY,
        session_mod.connection_credential_env_name("conn:review"): REVIEW_KEY,
        session_mod.connection_credential_env_name("conn:spare"): WORK_KEY,
    }, env
    assert session_mod.connection_credential_env_name("conn:nokey") not in env
    assert session_mod.PROVIDER_KEY_ENV not in env


def test_a_closed_school_injects_no_role_keys(secrets):
    """鱼群关着就不该把角色连接的 key 放进子进程：用不到的东西一个字节都不多给。"""
    assert session_mod.role_credential_env(_document(school=False)) == {}


# ---------------------------------------------------------------- 2. 子进程环境
def test_the_child_environment_carries_each_roles_own_key(tmp_path, secrets, caplog):
    store = _store(tmp_path, _document())
    assistant, opened, _config_used = _opened_assistant(tmp_path, store, _document())
    with caplog.at_level(logging.WARNING):
        try:
            assistant.client()
        finally:
            assistant.close()
    assert len(opened) == 1, opened
    env = opened[0]["env"]
    assert env[session_mod.connection_credential_env_name("conn:work")] == WORK_KEY
    assert env[session_mod.connection_credential_env_name("conn:review")] == REVIEW_KEY
    # 主模型那把 key 走的是另一条通道（`--api-key-env`），两者互不覆盖
    assert env[session_mod.PROVIDER_KEY_ENV] == MAIN_KEY, env.get(session_mod.PROVIDER_KEY_ENV)
    # 缺 key 的那个角色被**点名**（只有身份，没有值）：执行层随后拒绝它时用户看得懂
    assert "custom:nokey@conn:nokey" in caplog.text, caplog.text
    for key in (MAIN_KEY, WORK_KEY, REVIEW_KEY):
        assert key not in caplog.text, "那条诊断把 key 打出来了"


def test_the_key_never_reaches_arguments_documents_or_logs(tmp_path, secrets, caplog):
    """key 只许出现在子进程环境里：argv / 已提交文档 / 日志一个字节都没有。"""
    document = _document()
    store = _store(tmp_path, document)
    assistant, opened, _config_used = _opened_assistant(tmp_path, store, document)
    with caplog.at_level(logging.DEBUG):
        try:
            assistant.client()
            # 换代那条路也走一遍：它会把"变了什么"写进日志（只报组名，不带值）
            assistant.apply_capability_policy()
        finally:
            assistant.close()

    env = opened[0]["env"]
    assert env[session_mod.connection_credential_env_name("conn:work")] == WORK_KEY, (
        "前提不成立：key 根本没进环境，这条用例就证明不了任何事")

    arguments = " ".join(str(item) for item in opened[0]["extra_args"])
    for key in (MAIN_KEY, WORK_KEY, REVIEW_KEY):
        assert key not in arguments, f"argv 里出现了 key：{arguments}"
    # 交给子进程的那一份参数里，key 只许出现在 `env` 这一格
    for name, value in opened[0].items():
        if name == "env":
            continue
        assert WORK_KEY not in repr(value) and REVIEW_KEY not in repr(value), (
            f"连接参数 {name} 里出现了 key")

    # 已提交目录：只有 credentialRef（名字），值在钥匙串里
    with sqlite3.connect(store / "harness.sqlite3") as database:
        (raw,) = database.execute(
            "SELECT document FROM config_documents WHERE namespace = ?",
            ("harness.connections",)).fetchone()
    for key in (MAIN_KEY, WORK_KEY, REVIEW_KEY):
        assert key not in raw, "key 被写进了 fishSchool/连接文档"

    for record in caplog.records:
        text = record.getMessage()
        for key in (MAIN_KEY, WORK_KEY, REVIEW_KEY):
            assert key not in text, f"日志里出现了 key：{record.name}: {text}"


# ---------------------------------------------------------------- 3. 重启
def test_a_restart_rebuilds_the_same_environment_from_disk_and_keychain(tmp_path, secrets):
    """重启后仍只从"当前已提交目录 + 钥匙串"构造（不缓存、不落盘）。"""
    document = _document()
    store = _store(tmp_path, document)
    first, first_opened, _ = _opened_assistant(tmp_path, store, document)
    second, second_opened, _ = _opened_assistant(tmp_path, store, document)
    try:
        first.client()
        second.client()
    finally:
        first.close()
        second.close()
    work_name = session_mod.connection_credential_env_name("conn:work")
    assert first_opened[0]["env"][work_name] == second_opened[0]["env"][work_name] == WORK_KEY


# --------------------------------------- 2b. 父进程伪造的角色密钥（D4 复审，进程边界）
def test_a_parent_forged_role_key_never_reaches_the_child(tmp_path, secrets, monkeypatch):
    """父进程里伪造的角色密钥：整族先按前缀清除，再由这一代逐名精确放回。

    修前：`_child_env` 只清那几条产品名字，`PET_HARNESS_CONN_KEY_*` 是逐条连接派生的，
    静态表枚举不出来 ⇒ 父进程里任何一个变量只要撞上 digest 就被 Rust 工厂照名字读到，
    也就是"绝不回退父 key"在**进程层面**不成立。这一条钉两半：

    * 这一代**有** key 的那几条连接 → 子环境里是产品从钥匙串取的那把（角色配置仍然生效）；
    * 这一代**没有** key 的连接（`conn:nokey`）与一个完全无关的同前缀名字 → 子环境里
      根本没有那个变量，父进程伪造的那把不会被顶上去。
    """
    document = _document()
    store = _store(tmp_path, document)
    names = {connection_id: session_mod.connection_credential_env_name(connection_id)
             for connection_id in ("conn:main", "conn:work", "conn:review", "conn:nokey")}
    forged = {name: f"sentinel-parent-forged-{connection_id}"
              for connection_id, name in names.items()}
    # 前缀本身就是判据，不是名单：一个格式相同、与任何连接都无关的名字同样要被清掉。
    unrelated = session_mod.ROLE_CREDENTIAL_ENV_PREFIX + "0123456789ABCDEF"
    forged[unrelated] = "sentinel-parent-forged-unrelated"
    for name, value in forged.items():
        monkeypatch.setenv(name, value)

    assistant, opened, _cfg_used = _opened_assistant(tmp_path, store, document)
    try:
        assistant.client()
    finally:
        assistant.close()
    env = opened[0]["env"]
    # 角色配置仍然生效：两条角色连接拿到的都是产品从钥匙串取的那把（不是父进程那份）
    assert env[names["conn:work"]] == WORK_KEY, "力工那条连接的角色密钥被父进程顶掉了"
    assert env[names["conn:review"]] == REVIEW_KEY, "审核那条连接的角色密钥被父进程顶掉了"
    assert env[names["conn:main"]] == MAIN_KEY, "主脑那条连接的角色密钥被父进程顶掉了"
    # 这一代没有 key 的、以及完全无关的同前缀名字：一个都不许留下
    assert names["conn:nokey"] not in env, "这条连接没有 key，父进程伪造的那把不许顶上来"
    assert unrelated not in env, ("同前缀但无关的名字必须被清掉：前缀是判据，不是名单")
    for value in forged.values():
        assert value not in json.dumps(env, ensure_ascii=False), "父进程的伪造值进了子环境"


# ---------------------------------------------------------------- 4. 主模型旧行为
def test_the_main_model_key_and_arguments_are_unchanged(tmp_path, secrets):
    """主模型那条通道原样：`--api-key-env` + `PROVIDER_KEY_ENV` 里的 key，一个字节不改。"""
    document = _document()
    store = _store(tmp_path, document)
    config = _config(tmp_path, store)
    args, env, refusal = session_mod.provider_cli_detail(config)
    assert refusal == "", refusal
    assert args[args.index("--api-key-env") + 1] == session_mod.PROVIDER_KEY_ENV
    assert env == {session_mod.PROVIDER_KEY_ENV: MAIN_KEY}, env

    # 角色密钥不改变这件事：argv 与主 key 都还在，角色变量只是并排多出来的
    assistant, opened, _ = _opened_assistant(tmp_path, store, document, config=config)
    try:
        assistant.client()
    finally:
        assistant.close()
    assert opened[0]["env"][session_mod.PROVIDER_KEY_ENV] == MAIN_KEY
    assert session_mod.connection_credential_env_name("conn:work") in opened[0]["env"]
    assert opened[0]["extra_args"] == assistant.args


# ------------------------------- 7. 凭据状态：给鱼群页那四个字（F2 Task 3 复审）
def test_connection_credential_states_say_present_missing_or_no_reference():
    """每条连接一个状态词：有 key / 缺 key / 连凭据条目都没有。**不返回任何值**。"""
    from pet.assistant import fish_catalog

    document = _document()
    keys = {"provider/main": MAIN_KEY, "provider/work": ""}   # 力工那条连接没有 key
    states = session_mod.connection_credential_states(
        document, get_secret=lambda reference: keys.get(reference, ""))
    assert states["conn:main"] == fish_catalog.CREDENTIAL_PRESENT
    assert states["conn:work"] == fish_catalog.CREDENTIAL_MISSING_KEY
    assert states["conn:review"] == fish_catalog.CREDENTIAL_MISSING_KEY
    assert states["conn:nokey"] == fish_catalog.CREDENTIAL_MISSING_REF
    # 只回状态词：这把接口是给界面看的，任何 key 的值都不该从它这里出去
    allowed = {fish_catalog.CREDENTIAL_PRESENT, fish_catalog.CREDENTIAL_MISSING_KEY,
               fish_catalog.CREDENTIAL_MISSING_REF}
    assert set(states.values()) <= allowed, states
    assert MAIN_KEY not in json.dumps(states) and WORK_KEY not in json.dumps(states)


def test_a_failed_credential_read_is_raised_not_reported_as_available():
    """读钥匙串失败必须抛出去，由界面显示「未知」——绝不能悄悄当成"有 key"。"""
    document = _document()

    def broken(_reference):
        raise RuntimeError("keychain backend is down")

    with pytest.raises(RuntimeError, match="keychain"):
        session_mod.connection_credential_states(document, get_secret=broken)
