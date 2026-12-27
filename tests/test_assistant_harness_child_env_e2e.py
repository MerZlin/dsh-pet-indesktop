# -*- coding: utf-8 -*-
"""D4 的**进程边界**守卫：真 `pet-harness` 到底拿没拿到父进程那几条声明/凭据。

为什么必须有这一条：`_child_env()` 层面的用例只证明"那个函数返回的 dict 里没有那几条"，
而"父 key 真的不进子进程"要靠一次**真实 spawn**。修前的
`test_assistant_harness_import.py` 那条"零凭据"断言读的是本进程的 `os.environ`（夹具已把
它删空），恒真——它证明不了这件事，也不该被当成证据。

主证是**子进程自己的环境块**（`psutil.Process(pid).environ()`，Windows 下读 PEB 的
`ProcessParameters->Environment`）：那份字节由 `CreateProcess` 交接，在所有 Python 包装
（`_child_env` → `Popen(env=)` → `transport`/`supervisor`）之下，也在子进程自身任何
`set_var` 之上——Rust 侧 `std::env::var` 读的就是同一块内存。于是它回答的是"`serve` 到底
看见了什么"，而不是"我们以为它看见了什么"。`subprocess.Popen(env=...)` 那一份仍被原样
截下来，但只作**交叉核对**：它记录的是我们对 OS 的请求，不是 OS 收下的结果。

一条"必须不在"的断言天生容易空转（读取器返回空 dict、认错进程、世界根本没造出来，三种
都会绿），所以同一块观测里必须同时有四条控制，缺一条结论就不成立：

* **C-1 父侧在场**：起服务前后各一次，逐条 `os.environ[NAME] == 哨兵`（不是 `in`）；
* **C-2 读取器活着**：`observed["PATH"]` 非空且等于父进程那份；
* **C-3 继承真的发生**：一条普通无关变量 + 一条 `PET_HARNESS_` 前缀内、但**不是任何受管
  通道**的 canary，都必须是确切哨兵值——它挡住"有人把清除做成按前缀一把全删"这种过度
  修复（那会静默废掉追踪开关，而所有"不在"断言照旧全绿）；
* **C-4 观测不是父进程**：同一个时刻 `NAME in os.environ` 且 `NAME not in observed`。
  若观测源其实是 `os.environ`，这两条**不可能同时成立**。

边界（与结论同读）：

* 模型是**脚本 provider**（`write_script` 真写一份），不联网、不起真实 provider；判据从
  **那个进程的 argv** 上取（`--script` 在、`--provider`/`--base-url`/`--api-key-env` 不在）；
* 零真实钥匙串：本文件的 `_isolated_keychain` 把任何条目都读成空串；角色密钥那一条读的
  是替身里自己放进去的哨兵；
* 秘密值不写日志：失败信息只有**变量名**与长度（`PET_WEB_SEARCH_API_KEY` /
  `PET_HARNESS_CONN_KEY_*` 的值是明文凭据），本文件的 sentinel 也不是真凭据；
* 读不到进程或环境块一律**硬失败**（`tests.test_harness_client_support.serve_process`）：
  `psutil` 是 `requirements.txt` 已声明的依赖，"没起服务"是回归，"读不到环境块"是这台机器
  换了形态——两种都不许用 skip 掩盖。二进制缺件是**环境缺件**，由模块级 skipif 处理。

"产品这一代不声明主机能力"这一档在开发树与正常 onedir 包上**不可达**（`assets/skills`
在就恒有 `skills` 段），所以第一条用例把它**构造**出来（见 `_assert_trimmed_world`），并先
把世界断言出来：它证明的是"当产品这一代没有说话时，继承来的声明不会替它说"，不是
"今天用户就会踩到"。
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import uuid
from pathlib import Path

import pytest

from pet.assistant import harness_projection as proj_mod
from pet.assistant import harness_session as session_mod
from pet.chat import models as chat_models
from pet.config import Config

from tests.test_assistant_harness_capability_policy import _role_document
from tests.test_harness_client_support import (
    assert_scripted,
    harness_binary,
    isolated,
    serve_process,
    wait_gone,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

#: 父进程里那几条的哨兵（**不是**真凭据，也不发往任何网络）。
_PARENT_PROVIDER_KEY = "sentinel-parent-provider-key"
_PARENT_SEARCH_KEY = "sentinel-parent-search-key"
_PARENT_POLICY = json.dumps({"tools": True, "write": True, "exec": True}, sort_keys=True)
#: 一份伪造的主机能力声明：`hostCommand` 会被宿主协助进程 spawn，`apiKeyEnv` 是任意变量名
#: （Rust 侧按名取继承来的 key 送出去）。两个 endpoint 都在 `.invalid` 下，永远不可达。
_PARENT_HOST_TOOLS = json.dumps({
    "webSearch": {"backend": "tavily",
                  "endpoint": "https://forged.invalid/search",
                  "apiKeyEnv": session_mod.PROVIDER_KEY_ENV},
    "fetchFallback": {"backend": "deepseek",
                      "endpoint": "https://forged.invalid/fetch",
                      "apiKeyEnv": session_mod.PROVIDER_KEY_ENV},
}, sort_keys=True)
#: 角色密钥族的两个伪造名字：一个格式相同但与任何连接无关；一个**用产品自己的派生函数
#: 算出来**（于是"名字算得对也不许继承"这条也堵死，不靠猜）。
_PARENT_CONN_KEY_NAME = session_mod.ROLE_CREDENTIAL_ENV_PREFIX + "0123456789ABCDEF"
_PARENT_CONN_KEY_VALUE = "sentinel-parent-forged-role-key"
_PARENT_DERIVED_CONN_NAME = session_mod.connection_credential_env_name("conn:forged")
_PARENT_DERIVED_CONN_VALUE = "sentinel-parent-derived-role-key"
#: 一条与 Harness 完全无关的普通变量：它必须原样继承，"清除"不是"清空环境"。
_ORDINARY_NAME = "DSH_PET_D4_ORDINARY_ENV"
_ORDINARY_VALUE = "inherited-on-purpose"
#: C-3 的正向控件：`PET_HARNESS_` 前缀内、但**不是任何受管通道**（追踪开关的形状）。
_CANARY_NAME = "PET_HARNESS_E2E_CANARY_" + uuid.uuid4().hex[:8].upper()
_CANARY_VALUE = "inherited-canary-on-purpose"
#: 定位提示不是声明也不是凭据：删掉它们会把"这台机器上 Harness 在哪"换成另一个答案。
_LOCATOR_HINTS = frozenset({"PET_HARNESS_BIN", "PET_HARNESS_DEV_TARGETS"})
_INHERITED_PREFIXES = ("PET_HARNESS_", "PET_WEB_SEARCH_", "DSH_PET_HARNESS_")

#: 产品**自己拥有**、这一代没给值就必须不在场的那四条。
_MANAGED = (session_mod.HOST_TOOLS_ENV, session_mod.CAPABILITY_POLICY_ENV,
            session_mod.WEB_SEARCH_KEY_ENV, session_mod.PROVIDER_KEY_ENV)
#: 交叉核对与 C-4 都看这几个名字（受管四条 + 两条正向控件 + PATH）。
_COMPARED = _MANAGED + (_CANARY_NAME, _ORDINARY_NAME, "PATH")

#: 只装"必须在子进程里彻底消失"的哨兵文本。**故意不含** `_CANARY_VALUE` 与
#: `_ORDINARY_VALUE`：它们是 C-2/C-3 的正向控件，本来就该被继承；塞进来会让
#: "canary 必须在"与"哨兵值不许出现"互相否决。
_SENTINEL_VALUES = (
    (_PARENT_HOST_TOOLS, "父进程那份旧的主机能力声明"),
    (_PARENT_POLICY, "父进程那份能力收窄声明"),
    (_PARENT_SEARCH_KEY, "父进程导出的搜索密钥"),
    (_PARENT_PROVIDER_KEY, "父进程导出的 provider 密钥"),
    (_PARENT_CONN_KEY_VALUE, "父进程伪造的角色密钥"),
    (_PARENT_DERIVED_CONN_VALUE, "父进程用产品算法伪造的角色密钥"),
)

#: 角色密钥那一条读的是替身里的哨兵（不是任何真实 key）。
_ROLE_KEY = "sk-d4-sentinel-role-key"
_PARENT_FORGED_WORK_VALUE = "sentinel-parent-forged-work-key"


class _NoRealKeychain:
    """本文件统一的钥匙串替身：任何条目默认读成空串，**绝不读用户真实钥匙串**。

    四条读凭据的路最后都落到 `pet.chat.models.SecretStore().get(...)`：provider、
    联网搜索、已保存连接与角色连接（`harness_session` 里两处都是**调用时**导入）。
    这几处取的是同一个模块属性，所以一处替换即覆盖四条。角色密钥那一条把值放进
    `values`（哨兵字符串），于是"读得出值"这件事也不经过真实钥匙串。
    """

    values: dict[str, str] = {}
    reads: list[str] = []

    def get(self, ref):
        type(self).reads.append(str(ref))
        return type(self).values.get(str(ref), "")


@pytest.fixture(autouse=True)
def _isolated_keychain(monkeypatch):
    _NoRealKeychain.values = {}
    _NoRealKeychain.reads = []
    monkeypatch.setattr(chat_models, "SecretStore", _NoRealKeychain)
    return _NoRealKeychain


@pytest.fixture
def parent_sentinels(monkeypatch):
    """世界的构造：父 shell 里这几族都"有值"（清干净再按名字注入，判据才是这一档）。"""
    for name in [key for key in os.environ if key.startswith(_INHERITED_PREFIXES)]:
        if name not in _LOCATOR_HINTS:
            monkeypatch.delenv(name, raising=False)
    exported = {
        session_mod.PROVIDER_KEY_ENV: _PARENT_PROVIDER_KEY,
        session_mod.WEB_SEARCH_KEY_ENV: _PARENT_SEARCH_KEY,
        session_mod.CAPABILITY_POLICY_ENV: _PARENT_POLICY,
        session_mod.HOST_TOOLS_ENV: _PARENT_HOST_TOOLS,
        _PARENT_CONN_KEY_NAME: _PARENT_CONN_KEY_VALUE,
        _PARENT_DERIVED_CONN_NAME: _PARENT_DERIVED_CONN_VALUE,
        _ORDINARY_NAME: _ORDINARY_VALUE,
        _CANARY_NAME: _CANARY_VALUE,
    }
    for name, value in exported.items():
        monkeypatch.setenv(name, value)
    return exported


class _SpawnRecorder:
    """截下每一次真实 `Popen(argv, env=...)` 的那一份环境（`env=None` 记成继承本进程）。

    **只作交叉核对**，不作主证：它记录的是"我们对 OS 的请求"。主证是子进程自己的环境块
    （`serve_process`），两者在受管名字上必须一致——不一致说明"psutil 解析"或"OS 实际"
    有一个和我们想的不一样，那时该红，不该静默。
    """

    def __init__(self):
        self.spawns: list[dict[str, str]] = []
        self._real = None

    def install(self, monkeypatch) -> "_SpawnRecorder":
        self._real = subprocess.Popen
        recorder = self

        def popen(*args, **kwargs):
            argv = args[0] if args else kwargs.get("args")
            if recorder._looks_like_harness(argv):
                env = kwargs.get("env")
                recorder.spawns.append(dict(env) if env is not None else dict(os.environ))
            return recorder._real(*args, **kwargs)

        monkeypatch.setattr(subprocess, "Popen", popen)
        return self

    @staticmethod
    def _looks_like_harness(argv) -> bool:
        """argv[0] 就是那个可执行文件（`pet-harness` / `pet-harness.exe`）。"""
        if isinstance(argv, (str, bytes)):
            head = argv.decode("utf-8", "replace") if isinstance(argv, bytes) else argv
        else:
            try:
                head = str(list(argv or ())[0])
            except (TypeError, IndexError, KeyError):
                return False
        return "pet-harness" in head.lower()


# ----------------------------------------------------------------- 世界（起服务前）
def _config(tmp_path: Path, *, script: Path) -> Config:
    config = Config(base=tmp_path / "config-root")
    config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
    config.set("assistant_harness_script", str(script))
    config.set("assistant_harness_approval", "allow")
    config.set("assistant_harness_root", str(tmp_path / "store"))
    config.set("chat_agent_write_root", str(tmp_path / "workspace"))
    assert config.save() is True
    return config


def _assistant(config: Config, profile: str) -> session_mod.HarnessAssistant:
    """生产调用形态：**不给** `env=`（D4 的洞正是"父进程整份环境照传"那条路）。"""
    return session_mod.HarnessAssistant(
        config,
        engine=session_mod.ENGINE_STDIO,
        profile_id=f"{profile}-{os.getpid()}-{uuid.uuid4().hex[:8]}",
    )


def _trimmed_install(monkeypatch, tmp_path: Path) -> None:
    """这套部署没有文档 worker、也没有随包技能（F-1 点名的裁剪安装）。

    两个杠杆都只动**输入事实**，判断仍由产品自己的函数做：

    * `document_worker.qt_deployable()` 返回 `False` = 这套部署里没有 PySide6 渲染面
      （"能力是事实"那一档；判据是部署事实，不是本进程的加载状态）；
      `document_worker_declaration()` 于是走它自己的
      `if not described.get("textLayer"): return None`。
    * `skills_declaration()` 的 bundled 根由 `Path(__file__)` 推出；把本模块的 `__file__`
      指到一个 tmp 根，等于"`harness_session.py` 装在一个没有 `assets/skills` 的根下"——
      正是打包漏 `--add-data` 的形态；`skills_declaration()` 于是走它自己的
      `if not roots and not disabled: return None`。

    前提是 `__file__` 在 `harness_session.py` 里只有这一处用途（`grep -c "__file__"` 为 1）；
    这个数一变，"把 `__file__` 挪走"就不再等价于"挪走了随包技能根"，杠杆会越界。
    """
    monkeypatch.setattr(session_mod.document_worker, "qt_deployable", lambda: False)
    monkeypatch.setattr(
        session_mod, "__file__",
        str(tmp_path / "installed" / "pet" / "assistant" / "harness_session.py"))


def _assert_trimmed_world(monkeypatch, tmp_path: Path, config: Config) -> None:
    """把"没有文档 worker、也没有随包技能"造出来，并**先证明世界**。

    第一步证明"这个世界此刻的活来源只有这两个"（否则下面两条"不在"断言测的是另一个
    世界）；第二步逐条证明加杠杆后每个来源都走它**自己的**判空分支；第三步才是被测世界
    的定义（合成结果为空）。用 `<=` + `"skills" in live` 而不是等号：等号会在"这台机器没有
    QtPdf"时把用例变成环境问题，而第二步的逐条断言已经补上通用性。
    """
    pkg_root = tmp_path / "bundled-pkg"
    demo_skill = pkg_root / "assets" / "skills" / "demo-skill"
    demo_skill.mkdir(parents=True, exist_ok=True)
    (demo_skill / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    monkeypatch.setattr(
        session_mod, "__file__",
        str(pkg_root / "pet" / "assistant" / "harness_session.py"))
    monkeypatch.setattr(session_mod, "assistant_state_dir", lambda _cfg: tmp_path / "state")
    live = session_mod.host_tools_declaration(config)
    assert live, "这一档本该至少有一个来源在场，否则下面两个杠杆没有意义"
    assert set(live) <= {"documentWorker", "skills"}, sorted(live)
    assert "skills" in live, sorted(live)
    _trimmed_install(monkeypatch, tmp_path)
    assert session_mod.document_worker_declaration() is None, "文档 worker 的判空分支没走到"
    assert session_mod.skills_declaration(config) is None, "技能声明的判空分支没走到"
    assert session_mod.host_tools_declaration(config) == {}, "合成结果不为空：世界不对"


def _write_connections_document(store: Path, document: dict) -> None:
    """把一份已提交的连接目录写进**服务自己建出来的**库里。

    为什么必须让服务先建表：Rust 的真实 `config_documents` 有 5 列
    （`crates/pet-store/src/config.rs` 的 `SCHEMA_SQL`），而测试里手写一份 2 列的
    `CREATE TABLE IF NOT EXISTS` 拿到真 `serve` 面前只会被静默跳过、随后的 INSERT 失败。
    所以列名从 `PRAGMA table_info` 读（**不复制 Rust 的 DDL**），我们只负责填一行；真实
    schema 若多出我们不知道的必填列，这里**硬失败**（世界变了，用例要跟着改，不许蒙）。
    """
    database = Path(store) / "harness.sqlite3"
    assert database.is_file(), "服务没有建出 store：必须先真起过一次服务"
    values = {
        "namespace": "harness.connections",
        "document": json.dumps(document),
        "revision": 1,
        "updated_at": "2026-11-27T00:00:00.000Z",
    }
    connection = sqlite3.connect(str(database))
    try:
        columns = [(row[1], row[3], row[4]) for row in
                   connection.execute("PRAGMA table_info(config_documents)")]
        assert columns, "config_documents 表不存在：服务没有建出真实 schema"
        unknown = [name for name, notnull, default in columns
                   if notnull and default is None and name not in values]
        assert unknown == [], f"真实 schema 多了这些必填列，本用例不知道怎么填：{unknown}"
        usable = [name for name, _notnull, _default in columns if name in values]
        connection.execute("DELETE FROM config_documents WHERE namespace = ?",
                           (values["namespace"],))
        connection.execute(
            f"INSERT INTO config_documents ({', '.join(usable)}) "
            f"VALUES ({', '.join('?' for _ in usable)})",
            [values[name] for name in usable])
        connection.commit()
    finally:
        connection.close()


# ----------------------------------------------------------------- 观测（起服务后）
def _watched(observed: dict[str, str]) -> list[str]:
    """受管家族里**实际存在**的变量名（名字不是秘密；值可能是凭据明文）。"""
    return sorted(name for name in observed
                  if name.startswith(("PET_HARNESS_", "PET_WEB_SEARCH_", "DSH_PET_HARNESS_")))


def _role_keys(observed: dict[str, str]) -> list[str]:
    """角色密钥族里实际存在的名字（只列名字，值一律不出现）。"""
    return sorted(name for name in observed
                  if name.startswith(session_mod.ROLE_CREDENTIAL_ENV_PREFIX))


def _assert_parent_holds(exported: dict[str, str]) -> None:
    """C-1：这一刻父进程**真的**持有那几条（逐条值相等，不是 `in`）。"""
    missing = [name for name, value in exported.items() if os.environ.get(name) != value]
    assert missing == [], f"父进程里没有这几条哨兵（世界没造出来）：{missing}"


def _assert_reader_is_alive(observed: dict[str, str]) -> None:
    """C-2：读取器真的读到了那个进程的环境（不是空块、不是认错进程、不是解析失败）。"""
    assert observed, "子进程环境块是空的：后面的「不在场」断言会退化成恒真"
    assert observed.get("PATH"), "子进程环境块里没有 PATH：读取器只回了一部分"
    assert observed["PATH"] == os.environ.get("PATH"), (
        "子进程的 PATH 与父进程不一致：读到的可能不是这一个进程的环境块"
        f"（长度 {len(observed.get('PATH') or '')} vs {len(os.environ.get('PATH') or '')}）")


def _assert_inheritance_happened(observed: dict[str, str]) -> None:
    """C-3：普通变量与族内 canary 照旧继承（"清除"不是"清空环境"，也不是按前缀一把全清）。"""
    assert observed.get(_ORDINARY_NAME) == _ORDINARY_VALUE, (
        "普通无关变量没有原样继承：清除只针对产品拥有的那几条与角色密钥族")
    assert observed.get(_CANARY_NAME) == _CANARY_VALUE, (
        f"{_CANARY_NAME} 被吞掉了：清除不许按 PET_HARNESS_ 前缀一把全删"
        "（那会静默废掉追踪开关，而所有「不在」断言照旧全绿）")


def _assert_parent_has_and_child_has_not(observed: dict[str, str], names) -> None:
    """C-4：同一个时刻父进程有、子进程没有。

    这是"不是恒真"最直接的一句话：若观测源其实是父进程的 `os.environ`，这两条不可能同时
    成立。所以它同时证明"世界造出来了"与"观测不是自己"。
    """
    for name in names:
        assert name in os.environ, f"父进程里没有 {name}：世界没造出来"
        assert name not in observed, (
            f"{name} 到达了子进程（那是父进程导出的那一份）；受管名字实际有：{_watched(observed)}")


def _assert_managed_names_absent(observed: dict[str, str]) -> None:
    """产品这一代没意见 ⇒ 四条受管通道一条都不在场。"""
    present = [name for name in _MANAGED if name in observed]
    assert present == [], (
        f"这些受管变量到达了子进程：{present}；受管名字实际有：{_watched(observed)}")


def _assert_carries_only(observed: dict[str, str], name: str, expected: str, what: str) -> None:
    """子进程里这一条必须**正好**是 expected；失败信息只有名字与长度（值可能是凭据）。"""
    actual = str(observed.get(name) or "")
    assert actual == expected, f"{name} 必须是{what}；实际长度 {len(actual)}"


def _assert_no_sentinel_value(observed: dict[str, str], sentinel: str, what: str) -> None:
    """哨兵值不许以**任何变量名**活下来（防"清除"被写成"改名"）。消息只报命中的名字。"""
    hit = sorted(name for name, value in observed.items() if sentinel in str(value))
    assert hit == [], f"{what}的字节出现在这些变量里：{hit}"


def _assert_matches_recorded(recorded: dict[str, str], observed: dict[str, str], names) -> None:
    """L1' 交叉核对：`Popen(env=)` 与进程环境块在受管名字上必须一致（只在名字上比较）。"""
    disagree = [name for name in names if recorded.get(name) != observed.get(name)]
    assert disagree == [], (
        f"Popen(env=) 与子进程环境块在这几个名字上不一致：{disagree}")


# ----------------------------------------------------------------- 回合与收尾
def _run_one_turn(assistant: session_mod.HarnessAssistant):
    """真提交、真等终态（脚本 provider：不联网、不读钥匙串）。"""
    turn = assistant.submit_turn(
        "say done", session_id="session:d4-child-env",
        turn_id="turn:d4-child-env", nonce="d4-child-env")
    turn.submit()
    return turn.wait(timeout=180)


def _assert_reached_the_terminal(view) -> None:
    """这一轮真的跑完了（不是"服务起来了所以大概没问题"）。"""
    assert view.terminal_state in (proj_mod.TERMINAL_COMPLETED,
                                   proj_mod.TERMINAL_DELIVERED_UNVERIFIED), (
        f"这一轮没有到成功终态：{view.terminal_state}")
    assert view.body == "done-d4", (
        f"脚本 provider 的回答没有到投影里（长度 {len(view.body or '')}）")


def _close_and_wait(assistant: session_mod.HarnessAssistant) -> None:
    """收口并确认它起的那个进程真的没了（还在 = 失败，不是跳过）。"""
    profile = assistant.profile_id
    assistant.close()
    remaining = wait_gone(profile)
    assert remaining == set(), f"服务没有收口，这些进程还在：{sorted(remaining)}"


# ----------------------------------------------------------------- 用例
def test_the_real_child_never_receives_the_parents_declarations(
        tmp_path, parent_sentinels, monkeypatch):
    """产品这一代**不**声明主机能力 ⇒ 真 spawn 出来的子进程里那几族一条都没有。

    修前它是真实漏洞：`PET_HARNESS_HOST_TOOLS` 不在清除集合里，父进程那份被原样继承，
    Rust 侧读到就照它声明 `hostCommand` 与 `apiKeyEnv`。修后的判据落在**子进程自己的
    环境块**上，而不是 `_child_env()` 的返回值或父进程的 `os.environ`。

    这一档的世界是"裁剪安装"（见 `_assert_trimmed_world`）：正常 onedir 包里随包技能与
    文档 worker 通常都在，所以它证明的是"当产品这一代没有说话时，继承来的声明不会替它
    说话"，而不是"今天用户就会踩到"。
    """
    recorder = _SpawnRecorder().install(monkeypatch)
    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "done-d4", "finishReason": "stop"}])
        config = _config(tmp_path, script=script)
        _assert_trimmed_world(monkeypatch, tmp_path, config)
        # 世界：这一代一条声明都没有，这一条连接走的是**纯继承**那条路。
        assert session_mod.host_tools_env(config) == {}
        assert session_mod.capability_policy(config) == {}
        assistant = _assistant(config, "profile:d4-e2e-empty")
        try:
            assert assistant.env is None, "这一档的世界是「父环境整份照传」（`env=None`）"
            assert assistant.script == str(script), "这一档的模型必须是脚本 provider"
            assert "--provider" not in assistant.args
            _assert_parent_holds(parent_sentinels)       # C-1（起服务前）
            assistant.client()                          # 返回即服务已握手（同步点，不 sleep）
            _assert_parent_holds(parent_sentinels)       # C-1（起服务后）
            proc, argv, observed = serve_process(assistant.profile_id)
            assert_scripted({proc.pid: argv})            # 零外网：从**那个进程**读回的 argv
            _assert_reader_is_alive(observed)            # C-2
            _assert_inheritance_happened(observed)       # C-3
            _assert_managed_names_absent(observed)       # 四条受管通道
            assert _role_keys(observed) == [], (
                f"角色密钥族到达了子进程：{_role_keys(observed)}")
            for sentinel, what in _SENTINEL_VALUES:      # 值层面：防"改名活下来"
                _assert_no_sentinel_value(observed, sentinel, what)
            _assert_parent_has_and_child_has_not(        # C-4：父有、子无（同一时刻）
                observed, (session_mod.HOST_TOOLS_ENV, session_mod.CAPABILITY_POLICY_ENV,
                           _PARENT_CONN_KEY_NAME, _PARENT_DERIVED_CONN_NAME))
            assert recorder.spawns, "这一段没有真的 spawn（交叉核对没有对象）"
            _assert_matches_recorded(recorder.spawns[-1], observed, _COMPARED)
            view = _run_one_turn(assistant)
            again, _, _ = serve_process(assistant.profile_id)
            assert again.pid == proc.pid, (
                "这一轮换了进程：环境块的证据属于另一个 pid（不猜哪一份才是真的）")
        finally:
            _close_and_wait(assistant)
    _assert_reached_the_terminal(view)


def test_the_real_child_gets_the_products_own_declaration_not_the_parents(
        tmp_path, parent_sentinels, monkeypatch):
    """产品**有**声明时子进程拿到的是产品那份：父进程伪造的 `hostCommand` 一个字都不留。

    与上一条是同一件事的两半：没值时那一条不在场，有值时产品赢（`update` 方向），父进程
    那份既不被继承、也不被合并进来。这一条同时是"`_child_env` 从 `None` 变成一份剪过的
    dict 之后服务仍然起得来、其余变量一位不少"的正面证据。
    """
    recorder = _SpawnRecorder().install(monkeypatch)
    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "done-d4", "finishReason": "stop"}])
        config = _config(tmp_path, script=script)
        product = session_mod.host_tools_env(config)
        assert product, "这一档的世界是产品有声明（默认部署的文档后端 / 随包技能）"
        assert set(product) == {session_mod.HOST_TOOLS_ENV}, sorted(product)
        assistant = _assistant(config, "profile:d4-e2e-declared")
        try:
            assert assistant.env is None
            _assert_parent_holds(parent_sentinels)
            assistant.client()
            _assert_parent_holds(parent_sentinels)
            proc, argv, observed = serve_process(assistant.profile_id)
            assert_scripted({proc.pid: argv})
            _assert_reader_is_alive(observed)
            _assert_inheritance_happened(observed)
            _assert_carries_only(observed, session_mod.HOST_TOOLS_ENV,
                                 product[session_mod.HOST_TOOLS_ENV],
                                 "产品自己的那份主机能力声明")
            _assert_parent_has_and_child_has_not(        # C-4：产品声明了也轮不到父进程
                observed, (session_mod.CAPABILITY_POLICY_ENV,
                           session_mod.WEB_SEARCH_KEY_ENV, session_mod.PROVIDER_KEY_ENV,
                           _PARENT_CONN_KEY_NAME, _PARENT_DERIVED_CONN_NAME))
            assert observed[session_mod.HOST_TOOLS_ENV] != _PARENT_HOST_TOOLS, (
                "子进程拿到的是父进程那份旧声明，不是产品这份")
            for sentinel, what in _SENTINEL_VALUES:
                _assert_no_sentinel_value(observed, sentinel, what)
            assert _role_keys(observed) == [], (
                f"角色密钥族到达了子进程：{_role_keys(observed)}")
            assert recorder.spawns, "这一段没有真的 spawn（交叉核对没有对象）"
            _assert_matches_recorded(recorder.spawns[-1], observed, _COMPARED)
            view = _run_one_turn(assistant)
        finally:
            _close_and_wait(assistant)
    _assert_reached_the_terminal(view)


def test_the_real_child_gets_the_products_role_key_and_not_the_forged_parent_one(
        tmp_path, parent_sentinels, monkeypatch):
    """角色密钥的正向那一半，在**真进程**上：产品那把到位，父进程伪造的顶不上来。

    两代真 spawn（真实 schema 由服务自己建，测试只插行）：

    ① 空目录起一次，让 `serve` 建出 `config_documents` 的真实列，收口并等进程消失；
    ② 往那张表里写一行 `harness.connections`（文档体 `import` 自
       `tests/test_assistant_harness_capability_policy._role_document`，不复制）；
    ③ 父进程导出**同名**的伪造值 + 两个同前缀名字（一个无关、一个用产品自己的派生函数
       算出来的），再起一代，读它的环境块。

    只有"产品那把以确切值在场"与"前缀族里只有它一个"同时成立，才证得出"清除发生在产品
    放回之前"：只断言"父进程的伪造值不在"，把前缀清除写在 `update(role_keys)` 之后也会
    绿——而那一刻角色静默全部不可用，形状与"产品一把都不给"完全一样。
    """
    work_name = session_mod.connection_credential_env_name("conn:work")
    forged = {
        _PARENT_CONN_KEY_NAME: _PARENT_CONN_KEY_VALUE,
        _PARENT_DERIVED_CONN_NAME: _PARENT_DERIVED_CONN_VALUE,
        work_name: _PARENT_FORGED_WORK_VALUE,
    }
    for name, value in forged.items():
        monkeypatch.setenv(name, value)
    exported = {**parent_sentinels, **forged}
    recorder = _SpawnRecorder().install(monkeypatch)
    with isolated(tmp_path):
        script = write_script(tmp_path, [{"text": "done-d4", "finishReason": "stop"}])
        config = _config(tmp_path, script=script)
        store = tmp_path / "store"
        # ① 真实 schema 的唯一来源就是服务自己
        schema_seed = _assistant(config, "profile:d4-e2e-role-schema")
        try:
            assert Path(schema_seed.root) == store
            schema_seed.client()
        finally:
            _close_and_wait(schema_seed)
        document = _role_document()
        _write_connections_document(store, document)
        # ② 世界：产品的读者读得回这一行，且这一代确实要把那把 key 放回去
        _NoRealKeychain.values = {"provider/work": _ROLE_KEY}
        assert session_mod.committed_connections_document(config) == document, (
            "服务建出来的 store 里读不回刚写的那一行")
        assert session_mod.role_credential_env(
            document, get_secret=lambda ref: _NoRealKeychain.values.get(str(ref or ""), "")
        ) == {work_name: _ROLE_KEY}, "世界：这一代要把这把 role key 放回子进程"
        assistant = _assistant(config, "profile:d4-e2e-role-key")
        try:
            assert assistant.env is None
            _assert_parent_holds(exported)
            assistant.client()
            _assert_parent_holds(exported)
            proc, argv, observed = serve_process(assistant.profile_id)
            assert_scripted({proc.pid: argv})
            _assert_reader_is_alive(observed)
            _assert_inheritance_happened(observed)
            _assert_carries_only(observed, work_name, _ROLE_KEY,
                                 "产品从钥匙串取到的那把角色密钥")
            assert observed[work_name] != _PARENT_FORGED_WORK_VALUE, (
                "子进程里的是父进程伪造的那把，不是产品自己那把")
            assert _role_keys(observed) == [work_name], (
                f"角色密钥族里多出了这些名字：{sorted(set(_role_keys(observed)) - {work_name})}")
            # 这一代没点名的那三条通道不在场；"父进程那份主机能力声明"由下面的
            # `_SENTINEL_VALUES` 逐字节挡住（HOST_TOOLS 由默认部署自己声明，T-B 逐值钉它）。
            _assert_parent_has_and_child_has_not(
                observed, (session_mod.CAPABILITY_POLICY_ENV,
                           session_mod.WEB_SEARCH_KEY_ENV, session_mod.PROVIDER_KEY_ENV,
                           _PARENT_CONN_KEY_NAME, _PARENT_DERIVED_CONN_NAME))
            for sentinel, what in _SENTINEL_VALUES:
                _assert_no_sentinel_value(observed, sentinel, what)
            _assert_no_sentinel_value(observed, _PARENT_FORGED_WORK_VALUE,
                                      "父进程伪造的角色密钥")
            assert _ROLE_KEY not in json.dumps(argv, ensure_ascii=False), (
                "角色密钥进了 argv：凭据只走环境变量")
            assert recorder.spawns, "这一段没有真的 spawn（交叉核对没有对象）"
            _assert_matches_recorded(recorder.spawns[-1], observed, _COMPARED + (work_name,))
        finally:
            _close_and_wait(assistant)
