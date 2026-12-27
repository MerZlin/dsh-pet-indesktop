# -*- coding: utf-8 -*-
"""本机引擎不认证（`connections[].authMode`）：设置页写下的那一句话，一路走到子进程与请求头。

四个接缝各用一组判据钉住（`contracts/config.md` §6.3）——每一条都是"用户说了、代码却
悄悄说了别的"能发生的形状：

1. **设置页**：只有显式「不认证」才写 `authMode: "none"`；缺省那一种整格不写，于是用旧
   版本保存过的连接再保存一遍，文档与保存之前逐字相同。
2. **启动**：文档里那句 `none` → argv 带 `--auth-mode none`，且**没有** `--api-key-env`、
   子进程环境里**没有** key——钥匙串一次都不读。
3. **旧行为**：没有这一格的连接，argv 与接线之前逐字节相同（`--api-key-env` 在位、key
   只走 env）。
4. **探测**：空 key 的 `GET /models` 不带任何凭据头，有 key 时是 `Bearer …`。跑在 loopback
   上，一个字节都不出这台机器（不碰任何真实服务商）。
5. **角色连接**：同一句话也管角色那条腿——`none` 的连接既不读钥匙串也不注入
   `PET_HARNESS_CONN_KEY_*`（鱼群页报 `not_required`，不是"缺密钥"），`bearer` 的连接照旧
   逐条精确注入。
6. **运行中改认证**：认证方式是 `serve` 进程的启动事实，改了必须换代。`authMode` 体现在
   argv（`--auth-mode` 在不在、`--api-key-env` 在不在），**同一个凭据条目换了值只体现在
   子进程环境**（argv 一位不变）——两条都换代，不许沿用旧认证。

写坏的拼写（`nnoe`）在两端都不被四舍五入：服务端保存时拒，这里读到也拒（`auth_mode_of`）
——读成 `bearer` 就是把用户刚说"别发"的凭据照发。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import settings_copy  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant.ai_settings import AiSettingsWindow  # noqa: E402
from pet.assistant.ai_settings_client import AiSettingsClient, probe_connection  # noqa: E402
from pet.chat import models  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_first_connect import Connection  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------- 夹具
#: 本机引擎那条连接的地址形状（loopback + OpenAI 兼容 + 没有云端凭据）。
LOCAL_BASE_URL = "http://127.0.0.1:11434/v1"


def _document(*, auth=None, credential_ref="provider/local"):
    """一份只住着「本机引擎」那一条连接的 `harness.connections` 文档。

    `auth=None` = 文档里**没有**这一格（旧连接、缺省 `bearer`）；`auth="none"` = 用户显式
    说过"这条连接不发凭据"。
    """
    row = {
        "connectionId": "conn:local",
        "protocol": "openai_chat",
        "baseUrl": LOCAL_BASE_URL,
        "models": [{"id": "local-model", "facts": {}}],
    }
    if credential_ref:
        row["credentialRef"] = credential_ref
    if auth is not None:
        row["authMode"] = auth
    return {
        "connections": [row],
        "assistantModelRef": {"connectionId": "conn:local", "modelId": "local-model"},
    }


def _row(document):
    return (document.get("connections") or [{}])[0]


#: 本机引擎之外的那条云端连接（角色的另一条腿）。地址是 `.invalid`：一个字节都不出机器。
CLOUD_BASE_URL = "https://cloud.example.invalid/v1"


def _facts():
    """模型成对声明了窗口/输出（自动候选池过滤的一项能力事实）。"""
    return {"contextWindow": {"value": 131072, "source": "user"},
            "maxOutputTokens": {"value": 8192, "source": "user"}}


def _school(*, local_auth="none"):
    """两条连接 + 三只角色：本机引擎那条（`local_auth` 可调）与云端那条（带密钥）。

    主脑与力工都挂在本机那条连接上（同一个 `authMode`，两个角色），审核挂在云端那条——
    于是"这条连接不认证"与"这条连接有 key"在同一次计算里同时在场。
    """
    local = {
        "connectionId": "conn:local",
        "protocol": "openai_chat",
        "baseUrl": LOCAL_BASE_URL,
        "credentialRef": "provider/local",
        "models": [{"id": "local-model", "facts": _facts()}],
    }
    if local_auth is not None:
        local["authMode"] = local_auth
    return {
        "connections": [
            local,
            {
                "connectionId": "conn:cloud",
                "protocol": "openai_chat",
                "baseUrl": CLOUD_BASE_URL,
                "credentialRef": "provider/cloud",
                "models": [{"id": "cloud-model", "facts": _facts()}],
            },
        ],
        "assistantModelRef": {"connectionId": "conn:local", "modelId": "local-model",
                              "protocol": "openai_chat"},
        "fishSchool": {
            "enabled": True,
            "roles": [
                {"roleId": "coordinator", "name": "主脑肥鱼", "kind": "coordinator",
                 "modelRef": None, "enabled": True},
                {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
                 "modelRef": {"connectionId": "conn:local", "modelId": "local-model"},
                 "enabled": True},
                {"roleId": "reviewer", "name": "审核肥鱼", "kind": "reviewer",
                 "modelRef": {"connectionId": "conn:cloud", "modelId": "cloud-model"},
                 "enabled": True},
            ],
        },
    }


def _pick(combo, value):
    """模拟用户在下拉里选了值 `value`（走 `activated`：程序回填不发它）。"""
    index = combo.findData(value)
    assert index >= 0, (value, [combo.itemData(i) for i in range(combo.count())])
    combo.setCurrentIndex(index)
    combo.activated.emit(index)
    owner = combo.window()
    wait = getattr(owner, "wait_for_idle", None)
    if callable(wait):
        wait()


def _patched(connection):
    """最后一笔写盘的文档（服务端收到的那一份）。"""
    assert connection.patches, "这一页应当自己写盘（没有保存按钮）"
    return dict(connection.patches[-1]["patch"])


def _store(tmp_path, document):
    """把文档写进 `harness.sqlite3`，形状与配置服务提交后的库一致。"""
    store = tmp_path / "store"
    store.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(store / "harness.sqlite3")) as connection, connection:
        connection.execute("CREATE TABLE config_documents (namespace TEXT, document TEXT)")
        connection.execute("INSERT INTO config_documents VALUES (?, ?)",
                           ("harness.connections", json.dumps(document)))
    return store


def _reseed(store, document):
    """用户在设置页又保存了一次：库里那一行换成新文档（同一个库、同一条 namespace）。"""
    with closing(sqlite3.connect(store / "harness.sqlite3")) as connection, connection:
        connection.execute("DELETE FROM config_documents WHERE namespace = ?",
                           ("harness.connections",))
        connection.execute("INSERT INTO config_documents VALUES (?, ?)",
                           ("harness.connections", json.dumps(document)))


class _Secrets:
    """钥匙串替身：记下被问了哪些条目（`none` 的连接**一条都不该被问**）。"""

    def __init__(self, values=None):
        self.values = dict(values or {})
        self.asked: list[str] = []

    def get(self, ref):
        self.asked.append(str(ref))
        return self.values.get(str(ref), "")


def _config(tmp_path, store):
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_root", str(store))
    return config


# ----------------------------------------------------------------- 1. 设置页（唯一写者）
def test_the_page_records_no_auth_only_when_the_user_says_so(app):
    """显式「不认证」→ 文档里那一格是 `none`；改回「带密钥」→ 那一格**整格消失**。"""
    connection = Connection(_document())
    window = AiSettingsWindow(AiSettingsClient(connection))
    assert window.wait_for_idle()
    try:
        # 旧连接（文档里没有这一格）读成缺省那一档，且页面没替用户写过任何东西
        assert window.auth_combo.currentData() == "bearer"
        assert connection.patches == []

        _pick(window.auth_combo, "none")
        assert _row(_patched(connection))["authMode"] == "none"

        _pick(window.auth_combo, "bearer")
        assert "authMode" not in _row(_patched(connection)), (
            "缺省那一种不该在文档里留一格——旧连接保存一遍必须逐字不变："
            f"{_row(_patched(connection))}")
    finally:
        window.deleteLater()


def test_saving_an_old_connection_does_not_grow_an_auth_field(app):
    """一次无关的改动（换地址）不会给旧连接添上 `authMode`：缺省就是不写。"""
    connection = Connection(_document())
    window = AiSettingsWindow(AiSettingsClient(connection))
    assert window.wait_for_idle()
    try:
        window.base_url_edit.setText("http://127.0.0.1:8000/v1")
        window.base_url_edit.editingFinished.emit()
        assert window.wait_for_idle()
        row = _row(_patched(connection))
        assert row["baseUrl"] == "http://127.0.0.1:8000/v1"
        assert "authMode" not in row, row
    finally:
        window.deleteLater()


def test_a_connection_that_already_says_none_reads_back_as_none(app):
    """读回来那一格对准的那一项：用户上次说的话，进页就看得见（不必重选一次）。"""
    window = AiSettingsWindow(AiSettingsClient(Connection(_document(auth="none"))))
    assert window.wait_for_idle()
    try:
        assert window.auth_combo.currentData() == "none"
    finally:
        window.deleteLater()


def test_the_row_offers_both_ways_with_the_copy_from_one_place(app):
    """下拉里那两项与这一行的标题/说明都来自 `settings_copy`（页面里不写第二份中文）。"""
    window = AiSettingsWindow(AiSettingsClient(Connection(_document())))
    assert window.wait_for_idle()
    try:
        labels = [window.auth_combo.itemText(index)
                  for index in range(window.auth_combo.count())]
        assert labels == list(settings_copy.MODEL_AUTH_ITEMS), labels
        assert window._auth_row.title_text == settings_copy.MODEL_AUTH_TITLE
        assert window._auth_row.description_text == settings_copy.MODEL_AUTH_DESC
    finally:
        window.deleteLater()


# ------------------------------------------------------- 2. 保存后的文档 → 子进程 argv/env
def test_a_saved_no_auth_connection_reaches_the_child_without_a_key(tmp_path, monkeypatch):
    """设置保存 → 子进程 argv/env：`--auth-mode none` 在位，凭据那条线整条不在。"""
    secrets = _Secrets({"provider/local": "sk-must-not-travel"})
    monkeypatch.setattr(models, "SecretStore", lambda: secrets)

    config = _config(tmp_path, _store(tmp_path, _document(auth="none")))
    args, env, refusal = session_mod.provider_cli_detail(config)

    assert refusal == "", refusal
    assert args[args.index(session_mod.AUTH_MODE_FLAG) + 1] == "none"
    assert "--api-key-env" not in args, f"不认证的连接不该给子进程留凭据出口：{args}"
    assert env == {}, f"子进程环境里不许有 key（含空串占位）：{env}"
    assert session_mod.PROVIDER_KEY_ENV not in env
    assert secrets.asked == [], f"不认证的连接连钥匙串都不该读：{secrets.asked}"
    assert "sk-must-not-travel" not in " ".join(args)


def test_a_bearer_connection_keeps_the_argv_it_had_before_this_wiring(tmp_path, monkeypatch):
    """没有这一格的旧连接：argv 一个字节都不变，key 照旧只走 env。"""
    secrets = _Secrets({"provider/local": "sk-fixture-bearer"})
    monkeypatch.setattr(models, "SecretStore", lambda: secrets)

    config = _config(tmp_path, _store(tmp_path, _document()))
    args, env, refusal = session_mod.provider_cli_detail(config)

    assert refusal == "", refusal
    assert session_mod.AUTH_MODE_FLAG not in args, f"缺省不该在命令行上表态：{args}"
    assert args[args.index("--api-key-env") + 1] == session_mod.PROVIDER_KEY_ENV
    assert args[:6] == ("--provider", "openai_chat", "--model", "local-model",
                        "--base-url", LOCAL_BASE_URL)
    assert env == {session_mod.PROVIDER_KEY_ENV: "sk-fixture-bearer"}


def test_the_protocol_the_document_names_is_the_one_that_ships(tmp_path, monkeypatch):
    """`none` 与协议、地址、凭据引用出自**同一次**文档读：不许有一条来自别处。"""
    monkeypatch.setattr(models, "SecretStore", lambda: _Secrets())

    anthropic = _document(auth="none", credential_ref="provider/local")
    anthropic["connections"][0]["protocol"] = "anthropic_messages"
    config = _config(tmp_path, _store(tmp_path, anthropic))
    args, env, refusal = session_mod.provider_cli_detail(config)

    # 本版只有 OpenAI 兼容那一档兑现得了 `none`；产品不替服务端裁员，也不悄悄把开关丢掉
    # ——原样交出去，由 Harness 在构造提供者时拒绝（`FactoryError::UnsupportedAuthMode`）。
    assert args[args.index("--provider") + 1] == "anthropic_messages"
    assert args[args.index(session_mod.AUTH_MODE_FLAG) + 1] == "none"
    assert env == {} and refusal == ""


@pytest.mark.parametrize("stated", ["nnoe", "bearer", "  BeArEr  "])
def test_a_spelling_nobody_knows_is_refused_instead_of_rounded(tmp_path, monkeypatch, stated):
    """写坏的拼写不被四舍五入——两种圆整法都在替用户下相反的结论。"""
    secrets = _Secrets({"provider/local": "sk-must-not-travel"})
    monkeypatch.setattr(models, "SecretStore", lambda: secrets)

    config = _config(tmp_path, _store(tmp_path, _document(auth=stated)))
    args, env, refusal = session_mod.provider_cli_detail(config)

    if stated.strip().lower() == session_mod.AUTH_MODE_BEARER:
        # 大小写与首尾空白无所谓（`AuthMode::parse` 同一条口径）：这就是 bearer
        assert refusal == ""
        assert session_mod.AUTH_MODE_FLAG not in args
        return
    assert stated.strip().lower() in refusal, refusal
    assert all(mode in refusal for mode in session_mod.AUTH_MODES), refusal
    assert env == {}, f"读不懂就别把 key 交出去：{env}"
    assert "sk-must-not-travel" not in " ".join(args)
    assert secrets.asked == []


def test_a_launch_that_cannot_read_the_mode_still_says_why_it_cannot_submit(tmp_path, monkeypatch):
    """拒绝理由走 `submit_refusal`：用户看到一句话，而不是子进程退出码。"""
    monkeypatch.setattr(models, "SecretStore", lambda: _Secrets())
    config = _config(tmp_path, _store(tmp_path, _document(auth="nnoe")))

    assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
    try:
        said = assistant.submit_refusal()
        assert "nnoe" in said, said
        assert assistant.args.count("--auth-mode") == 0
    finally:
        assistant.close()


# --------------------------------------- 3. 角色连接：与主连接同一条口径（同一个判据）
def test_a_no_auth_role_is_never_asked_for_a_key():
    """角色连接的 `authMode: none`：钥匙串一条都不读，变量一个都不注入。

    这条连接不认证，读出来的那把 key 也没人会发出去（Rust `AuthMode::None` 连
    `PET_HARNESS_CONN_KEY_*` 都不读）；少读一次就是少一次明文进进程的机会。
    """
    secrets = _Secrets({"provider/local": "sk-local-must-not-travel",
                        "provider/cloud": "sk-cloud-fixture"})
    document = _school()

    env = session_mod.role_credential_env(document, get_secret=secrets.get)

    assert env == {session_mod.connection_credential_env_name("conn:cloud"):
                   "sk-cloud-fixture"}, env
    assert session_mod.connection_credential_env_name("conn:local") not in env
    assert "sk-local-must-not-travel" not in json.dumps(env)
    assert secrets.asked == ["provider/cloud"], (
        f"不认证的那条连接连钥匙串都不该读：{secrets.asked}")
    # "这条连接不认证"不是"这条连接缺钥匙"：一条健康的角色不许被报成坏的
    assert session_mod.roles_without_credentials(
        document, get_secret=secrets.get) == []


def test_a_bearer_role_still_gets_exactly_its_own_key():
    """带密钥的角色照旧逐条精确注入：同一份文档里另一条连接不认证，与它无关。"""
    secrets = _Secrets({"provider/local": "sk-local-fixture",
                        "provider/cloud": "sk-cloud-fixture"})
    document = _school(local_auth=None)      # 本机那条连接读作缺省那一档：bearer

    env = session_mod.role_credential_env(document, get_secret=secrets.get)

    assert env == {
        session_mod.connection_credential_env_name("conn:local"): "sk-local-fixture",
        session_mod.connection_credential_env_name("conn:cloud"): "sk-cloud-fixture",
    }, env
    # 每一条连接只读一次，而且读到的是它自己的凭据条目
    assert sorted(secrets.asked) == ["provider/cloud", "provider/local"], secrets.asked
    assert session_mod.roles_without_credentials(document, get_secret=secrets.get) == []


def test_a_bearer_role_without_a_key_is_still_named():
    """bearer 的那条连接读不出 key：照旧不给变量、照旧点名（与 `none` 是两件事）。"""
    secrets = _Secrets({"provider/cloud": "sk-cloud-fixture"})
    document = _school(local_auth=None)

    env = session_mod.role_credential_env(document, get_secret=secrets.get)
    missing = session_mod.roles_without_credentials(document, get_secret=secrets.get)

    assert session_mod.connection_credential_env_name("conn:local") not in env
    assert {connection for _role, connection in missing} == {"conn:local"}, missing


def test_a_no_auth_connection_reports_not_required_and_reads_no_keychain():
    """给鱼群页那一格状态：`not_required` 是第四种回答，同样不碰钥匙串。"""
    from pet.assistant import fish_catalog

    secrets = _Secrets({"provider/cloud": "sk-cloud-fixture"})
    states = session_mod.connection_credential_states(_school(), get_secret=secrets.get)

    assert states == {"conn:local": fish_catalog.CREDENTIAL_NOT_REQUIRED,
                      "conn:cloud": fish_catalog.CREDENTIAL_PRESENT}, states
    assert secrets.asked == ["provider/cloud"], secrets.asked


def test_the_child_environment_carries_a_key_only_for_the_roles_that_use_one(tmp_path, monkeypatch):
    """真子进程环境：不认证那条连接一个变量都没有，带密钥那条逐名精确放回。"""
    secrets = _Secrets({"provider/local": "sk-local-must-not-travel",
                        "provider/cloud": "sk-cloud-fixture"})
    monkeypatch.setattr(models, "SecretStore", lambda: secrets)
    config = _config(tmp_path, _store(tmp_path, _school()))

    assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
    try:
        env = assistant._child_env() or {}
        assert env[session_mod.connection_credential_env_name("conn:cloud")] == (
            "sk-cloud-fixture")
        assert session_mod.connection_credential_env_name("conn:local") not in env
        # 主连接自己也不认证：主模型那条通道同样一个字节都没有
        assert session_mod.PROVIDER_KEY_ENV not in env
        assert "sk-local-must-not-travel" not in json.dumps(dict(env))
    finally:
        assistant.close()


# ----------------------------------- 5. 运行中改认证：换代，不许沿用旧的那一份
def test_switching_to_no_auth_at_runtime_replaces_the_running_engine(tmp_path, monkeypatch):
    """用户在设置页选了「不认证」：下一回合必须是一条新连接，不是拿旧凭据接着跑。"""
    secrets = _Secrets({"provider/local": "sk-bearer-fixture"})
    monkeypatch.setattr(models, "SecretStore", lambda: secrets)
    store = _store(tmp_path, _document())
    config = _config(tmp_path, store)

    assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
    try:
        assert session_mod.AUTH_MODE_FLAG not in assistant.args
        first_env = assistant._child_env() or {}
        assert first_env[session_mod.PROVIDER_KEY_ENV] == "sk-bearer-fixture"
        asked_before = list(secrets.asked)
        assert asked_before, "这个世界里带密钥的连接本来会读一次钥匙串"

        _reseed(store, _document(auth="none"))     # ← 用户按下「不认证」并保存

        assert assistant.apply_capability_policy() is True, (
            "认证方式变了却沿用旧连接：跑着的 serve 还带着上一代的凭据")
        assert session_mod.AUTH_MODE_FLAG in assistant.args
        assert "--api-key-env" not in assistant.args
        assert session_mod.PROVIDER_KEY_ENV not in (assistant._child_env() or {})
        assert secrets.asked == asked_before, (
            f"切到不认证之后又在读钥匙串：{secrets.asked}")

        # 什么都没改时不许白换（每换一次都等于重起一次服务）
        assert assistant.apply_capability_policy() is False
    finally:
        assistant.close()


def test_resaving_the_key_swaps_the_connection_although_argv_is_identical(tmp_path, monkeypatch):
    """同一个凭据条目换了值：argv 一位不变，只有子进程环境变了——也必须换代。

    `--api-key-env` 点名的是**变量名**，不是值，所以"换 key"在 argv 上完全看不出来；
    不比这一份环境，跑着的 `serve` 就一直用旧 key 发请求（用户在设置页明明已经改过）。
    """
    secrets = _Secrets({"provider/local": "sk-gen-1"})
    monkeypatch.setattr(models, "SecretStore", lambda: secrets)
    config = _config(tmp_path, _store(tmp_path, _document()))

    assistant = session_mod.HarnessAssistant(config, engine=session_mod.ENGINE_STDIO)
    try:
        assert (assistant._child_env() or {})[session_mod.PROVIDER_KEY_ENV] == "sk-gen-1"
        argv = assistant.args
        assert assistant.apply_capability_policy() is False, "什么都没改却换了连接"

        secrets.values["provider/local"] = "sk-gen-2"      # ← 重存了一次 Key

        assert assistant.apply_capability_policy() is True, (
            "换了 Key 却沿用旧连接：子进程还拿着上一代那把")
        assert assistant.args == argv, "这条判据不该是靠 argv 抓到的（argv 本来就一样）"
        assert (assistant._child_env() or {})[session_mod.PROVIDER_KEY_ENV] == "sk-gen-2"
    finally:
        assistant.close()


# ----------------------------------------------------------- 4. 探测：请求头（loopback）
@contextmanager
def _endpoint():
    """本机上的一个 `GET /models`：把收到的**请求头**原样记下来。"""
    seen: list[dict[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen.append({name.lower(): value for name, value in self.headers.items()})
            body = json.dumps({"data": [{"id": "local-model"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

        def log_message(self, *args):  # noqa: D401 - 关掉 stderr 噪音
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", seen
    finally:
        server.shutdown()
        server.server_close()


_CREDENTIAL_HEADERS = ("authorization", "x-api-key", "x-goog-api-key")


def test_a_keyless_probe_sends_no_credential_header():
    """不认证的连接那条路（没有 key）：`/models` 上一个凭据头都没有。"""
    with _endpoint() as (base_url, seen):
        result = probe_connection({"protocol": "openai_chat", "baseUrl": base_url}, api_key="")
        assert result.ok is True, result
        assert result.models == ["local-model"]
    assert seen, "探测应当真的发了一次请求"
    leaked = [name for name in _CREDENTIAL_HEADERS if name in seen[0]]
    assert leaked == [], f"不认证的连接不该带这些头：{seen[0]}"


def test_a_bearer_probe_sends_the_key_in_the_header_and_nowhere_else():
    """同一个端点、同一份 key：头里有 `Bearer …`，结果里没有。"""
    with _endpoint() as (base_url, seen):
        result = probe_connection({"protocol": "openai_chat", "baseUrl": base_url},
                                  api_key="sk-loopback-only")
        assert result.ok is True, result
    assert seen[0]["authorization"] == "Bearer sk-loopback-only"
    assert "sk-loopback-only" not in result.message
    assert "sk-loopback-only" not in result.kind
