# -*- coding: utf-8 -*-
"""关窗选了「继续跑」之后，重开面板要**接回那条还在的连接**（不是新建一条）。

**修前是一条死路**（源码核对 + 实测）：`HarnessLane._detach_and_keep` 会把还活着的
`HarnessAssistant` 登记进 `harness_sessions._KEPT`，而全仓**没有 `take()` 的调用方**
（`grep -rn "take("` 只命中定义）⇒ 重开助手时新建一个 `HarnessAssistant`：stdio 形态下
等于再起一个 `pet-harness`（第二个实例还会被 store lease 拒），原来那条连接与它上面
还在跑的那一轮就留在表里没人取。用户视角：关窗时有一轮在跑，重开面板看不到它。

前四条用例各钉一个事实（真 Qt 面板，替身连接）；文件末尾另有真 stdio 接管用例：

1. 登记一条连接 → 关窗（走 keep 分支）→ 新建面板 → **零新建**、拿到的就是那条登记；
   接回之后登记被取走（不会第二次再接给别的面板）。
2. 登记那条已经探不通 → 不接回、**真的新建**、页内提示行如实说、死连接被关掉。
3. 对照：没有登记时照常新建，且屏上不多一句提示。
4. 探活是**有界**的（3 秒上限）且只碰已经开着的那条 `client`——不调
   `HarnessAssistant.client()`（那条路会新起一个服务，等于用"新开一条"冒充"还活着"）。

重开时等待 GUI 发布异步探活结果，再检查连接身份和生命周期。
"""

from __future__ import annotations

import os
import sys
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import harness_sessions as sessions_mod  # noqa: E402
from pet.assistant import problem_notice  # noqa: E402
from pet.assistant import session as session_view  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.assistant_qt_support import wait_for_qt  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import harness_binary  # noqa: E402

_APP: list = []


# --------------------------------------------------------------------------- 夹具
@pytest.fixture(autouse=True)
def _no_real_harness_binary(monkeypatch, tmp_path_factory):
    """这几条只关心"接不接回"，不关心怎么连：把二进制指到不存在的地方。

    与 `test_assistant_harness_lifecycle_close` 同一个理由——否则面板构造期那次
    `refresh_sessions` 会真的连上去并 spawn 一个 `pet-harness serve --stdio`。
    """
    missing = tmp_path_factory.mktemp("no-harness-bin") / "pet-harness-not-built.exe"
    monkeypatch.setenv("PET_HARNESS_BIN", str(missing))


@pytest.fixture(autouse=True)
def _clean_registry():
    """登记表是**进程级**的：进出一条用例各清一次，免得上一个用例的连接漏进来。"""
    sessions_mod.close_kept()
    yield
    sessions_mod.close_kept()


def _qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP.append(app)
    return app


# --------------------------------------------------------------------------- 替身
class _KeptClient:
    """被登记连接上的那一条 client（只实现探活会碰的两处）。"""

    transport = ""

    def __init__(self, error=None) -> None:
        self.failure = None
        self.error = error
        self.pings: list = []

    def ping(self, nonce="ping", *, timeout=None):
        self.pings.append((nonce, timeout))
        if self.error is not None:
            raise self.error
        return {"kind": "pong", "nonce": nonce}


class _KeptAssistant:
    """关窗时被登记的那条接线（真 `HarnessAssistant` 的鸭子类型替身）。"""

    transport = ""

    def __init__(self, error=None) -> None:
        self._client = _KeptClient(error)
        self._closed = False
        self.closed = 0
        self.detached = 0

    def detach_all(self) -> int:
        self.detached += 1
        return 0

    def close(self) -> None:
        self.closed += 1
        self._closed = True


class _KeptTurn:
    """在途回合的替身：关窗保留那条路只碰 `close()`。"""

    def __init__(self) -> None:
        self.closed = 0

    def cancel(self) -> None:
        pass

    def close(self) -> None:
        self.closed += 1


def _spy_new_assistants(monkeypatch) -> list:
    """数"新建了几条连接"：`HarnessAssistant` 的构造点就是面板侧的连接创建点。"""
    created: list = []

    class _NewAssistant:
        def __init__(self, config=None, *args, **kwargs) -> None:
            created.append(config)
            self.config = config
            self._client = None
            self._closed = False

        def available(self) -> bool:
            return False

        def unavailable_reason(self) -> str:
            return "spy：这条用例不连真服务"

        def close(self) -> None:
            self._closed = True

    monkeypatch.setattr(session_mod, "HarnessAssistant", _NewAssistant)
    return created


def _close_with_keep(panel, kept) -> str:
    """走一次**真的**关窗保留：`lane.close()` → `_detach_and_keep` → `keep()`。

    返回那条会话的线上 id（登记键就是它）。
    """
    lane = lane_mod.lane_for(panel)
    assert lane is not None, "引擎开着却没有 Harness 接线"
    lane._assistant = kept
    lane.turn = _KeptTurn()
    assert lane.keep_running_on_close() is True, "这条用例的前提是用户开了「关窗继续跑」"
    lane_mod.close_lane(panel)             # 面板侧的那一次收口（挂墓碑 + lane.close()）
    session_id = session_mod.session_token(panel._current_session_id())
    assert session_id in sessions_mod.kept_ids(), "关窗保留没有把连接登记进 _KEPT"
    return session_id


def _drop(panel) -> None:
    try:
        lane_mod.close_lane(panel)
    except Exception:  # noqa: BLE001 - 面板可能已经被释放
        pass
    panel.deleteLater()
    _pump_deferred()


def _session(tmp_path):
    """一条固定 id 的产品会话（两份面板都用它）。"""
    config = Config(base=tmp_path / "config-root")
    return session_view.new_session(
        config, provider_id="", system_prompt="")


# ============================================================ ⑥ 归属与替换
def test_take_from_another_config_directory_closes_the_connection_it_claims(tmp_path):
    """另一个配置目录取同名会话：不接回（归属不符），但**必须关掉**取出的连接。

    修前 `take()` 先 `pop` 再验 `index_path`，不符时直接 `return Kept()`：连接从登记表
    里消失、也没人 `close()`，它和上面还在跑的那一轮就成了没人持有的进程。
    """
    first_cfg = Config(base=tmp_path / "config-a")
    second_cfg = Config(base=tmp_path / "config-b")
    kept = _KeptAssistant()
    sessions_mod.keep(first_cfg, "session:same-id", kept)

    taken = sessions_mod.take(second_cfg, "session:same-id")

    assert taken.assistant is None and taken.notice == "", "跨目录同名会话不该接回"
    assert kept.closed == 1, "归属不符的取出连接没有关闭（连接与在途回合一起丢了）"
    assert kept._client.pings == [], "归属不符时不许探活"
    assert "session:same-id" not in sessions_mod.kept_ids(), "取出的登记没有被摘掉"


def test_take_in_the_same_directory_keeps_the_connection_open(tmp_path):
    """正控制：同一配置目录仍按原样接回，且不因上一修法误关活连接。"""
    config = Config(tmp_path)
    kept = _KeptAssistant()
    sessions_mod.keep(config, "session:same-id", kept)

    taken = sessions_mod.take(config, "session:same-id")

    assert taken.assistant is kept and taken.notice == ""
    assert kept.closed == 0, "接回的连接不许被关掉"


def test_keep_replacing_the_same_session_closes_the_previous_holder(tmp_path, caplog):
    """同一会话重复登记：新的 holder 覆盖旧的，旧的必须关掉并留一条日志。"""
    config = Config(tmp_path)
    old = _KeptAssistant()
    new = _KeptAssistant()
    sessions_mod.keep(config, "session:same-id", old)

    with caplog.at_level("INFO", logger=sessions_mod.__name__):
        sessions_mod.keep(config, "session:same-id", new)

    assert old.closed == 1, "被覆盖的旧 holder 泄漏了"
    assert new.closed == 0, "刚登记的新 holder 不该被关"
    assert any("旧" in record.getMessage() for record in caplog.records), (
        "替换旧 holder 没有留下记录")
    taken = sessions_mod.take(config, "session:same-id")
    assert taken.assistant is new
    assert new.closed == 0


def test_keep_with_the_same_holder_is_not_closed(tmp_path):
    """重复登记同一对象是幂等，不该把自己的活连接关两次。"""
    config = Config(tmp_path)
    kept = _KeptAssistant()
    sessions_mod.keep(config, "session:same-id", kept)
    sessions_mod.keep(config, "session:same-id", kept)

    assert kept.closed == 0
    assert sessions_mod.take(config, "session:same-id").assistant is kept


# ============================================================ ⑦ 真进程那条路
HARNESS_BINARY = harness_binary()
_real = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine")
