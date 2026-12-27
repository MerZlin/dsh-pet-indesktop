# -*- coding: utf-8 -*-
"""定时任务用例的公共夹具。**不是 test_ 模块**，pytest 不收集它。

替身只放在 spec 明确点名的注入面上（§4.1）：`engine` 的纯函数入参（`now` / `Presence`）、
`service._actions` 的动作替身、`store._atomic_write` 的失败注入、v2 协调器的端口替身。
**不**在产品代码里留"失败开关"。
"""

from __future__ import annotations

import copy
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from pet.agent_exec.coordinator import ExecResult
from pet.catalog import DEFAULT_CHARACTER
from pet.scheduler import engine, model, service as service_module, store, timeline


class MutableClock:
    """可注入的墙钟（§4.1：到期判定一律注入 now，禁止赌墙钟）。"""

    def __init__(self, moment: datetime | None = None) -> None:
        self.moment = moment or datetime(2026, 10, 23, 12, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.moment

    def advance(self, seconds: float) -> datetime:
        self.moment = self.moment + timedelta(seconds=float(seconds))
        return self.moment


class FakeDelivery:
    """呈现链替身：气泡 / 暂存队列 / 桌面通知三个计数各自可断言。"""

    def __init__(self, *, quiet: bool = False, surface: bool = True,
                 notifications: bool = True, bubble_ok: bool = True) -> None:
        self.quiet = quiet
        self.surface = surface
        self.notifications = notifications
        self.bubble_ok = bubble_ok
        self.bubbles: list[str] = []
        self.defers: list[str] = []
        self.notifies: list[tuple[str, str]] = []

    def presence(self) -> engine.Presence:
        return engine.presence_snapshot(quiet=self.quiet, surface=self.surface)

    def bubble(self, text: str, *, duration_ms: int = 8000) -> bool:
        if not self.bubble_ok:
            return False
        self.bubbles.append(str(text))
        return True

    def defer(self, text: str) -> None:
        self.defers.append(str(text))

    def notify(self, title: str, body: str) -> bool:
        if not self.notifications:
            return False
        self.notifies.append((str(title), str(body)))
        return True

    def notifications_enabled(self) -> bool:
        return self.notifications

    def total(self) -> int:
        return len(self.bubbles) + len(self.defers) + len(self.notifies)


class FakeConfirmer:
    """创建/取消确认卡替身：记录每次展示，按 `decision` 回答。"""

    def __init__(self, decision: str = "allow") -> None:
        self.decision = decision
        self.cards: list[dict] = []

    def confirm(self, card: dict) -> str:
        self.cards.append(dict(card))
        return self.decision


class StubCoordinator:
    """v2 `ExecCoordinator` 的最小替身（S6/S15/S17 的注入面）。

    `submit()` 的行为与真实现一致：**阻塞**到用户决定/取消/结束；`in_flight_of_origin`
    暴露在途请求，让调度器能在确认等待中定位自己的 `request_id` 并撤回（§2.11-V3）。
    """

    def __init__(self, result=None, *, block: bool = False) -> None:
        self.turns: list[tuple[str, str]] = []
        self.submissions: list[object] = []
        self.submitted_turn_uids: list[str] = []
        self.cancels: list[tuple[str, str]] = []
        self.released: list[str] = []
        self._entries: dict[str, tuple[str, str]] = {}
        self._events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()
        self.result = result or ("completed", "ok")
        self.block = block

    # ---- 回合 ------------------------------------------------------------

    def request_turn_supersede(self, turn_uid: str, *, origin: str = "user"):
        self.turns.append((str(turn_uid), str(origin)))
        return ()

    # ---- 在途观测 --------------------------------------------------------

    def in_flight_of_origin(self, origin: str = "scheduler"):
        with self._lock:
            return tuple(
                (request_id, state, turn_uid)
                for request_id, (state, turn_uid) in self._entries.items()
            )

    # ---- 取消 ------------------------------------------------------------

    def request_cancel(self, request_id: str, reason: str = "cancelled"):
        self.cancels.append((str(request_id), str(reason)))
        with self._lock:
            event = self._events.get(str(request_id))
            if event is not None:
                self._entries[str(request_id)] = ("terminal", self._entries[str(request_id)][1])
        if event is not None:
            event.set()
        return SimpleNamespace(accepted=True, stage="pending_confirm", terminal=None)

    def release(self, request_id: str) -> None:
        """让一次被阻塞的 submit 正常返回（模拟用户点了允许）。"""
        self.released.append(str(request_id))
        event = self._events.get(str(request_id))
        if event is not None:
            event.set()

    # ---- 提交 ------------------------------------------------------------

    def submit(self, submission):
        request_id = uuid.uuid4().hex
        self.submissions.append(submission)
        self.submitted_turn_uids.append(str(getattr(submission, "turn_uid", "")))
        event = threading.Event()
        with self._lock:
            self._entries[request_id] = ("pending_confirm", str(getattr(submission, "turn_uid", "")))
            self._events[request_id] = event
        if self.block:
            event.wait(10.0)
        with self._lock:
            self._entries.pop(request_id, None)
        status, code = self.result
        return ExecResult(
            request_id=request_id,
            status=str(status),
            code=str(code),
            reason="stub",
        )


#: 本进程内仍在跑的 Harness（用例收尾统一停表、join 线程）。
#:
#: 为什么必须有它：`spawn` 走真线程时，测试结束而 worker 还活着，下一个用例里
#: `QTest.qWait` 泵事件就可能碰到已经没人持有的 QObject（实机踩到过 access violation）。
#: 产品侧对应的是 `SchedulerService.stop()`——测试必须走同一条收口。
_LIVE_HARNESSES: list["Harness"] = []


def stop_all() -> None:
    for harness in list(_LIVE_HARNESSES):
        harness.stop()
    _LIVE_HARNESSES.clear()


class Harness:
    """一套"目录 + 服务 + 替身"的最小装配。"""

    def __init__(self, tmp_path, *, clock=None, delivery=None, presence=None,
                 coordinator=None, tool_runner=None, confirmer=None, spawn=None,
                 enabled=True, instance_id="", memory_lease=None,
                 receipt_lease=None) -> None:
        self.clock = clock or MutableClock()
        self.delivery = delivery or FakeDelivery()
        self.presence = presence or (lambda: self.delivery.presence())
        self.coordinator = coordinator
        self.confirmer = confirmer or FakeConfirmer()
        self.store = store.SchedulerStore(tmp_path, instance_id)
        self._threads: list[threading.Thread] = []
        if spawn == "threads":
            spawn = self.spawn_thread()
        self.spawn = spawn if spawn is not None else self._spawn_inline
        self._enabled = enabled
        self.service = service_module.SchedulerService(
            config_dir=tmp_path,
            instance_id=instance_id,
            store_override=self.store,
            delivery=self.delivery,
            presence_provider=self.presence,
            enabled_provider=lambda: self._enabled,
            coordinator_provider=lambda: self.coordinator,
            tool_runner=tool_runner,
            clock=self.clock,
            confirmed_by=self.confirmer,
            memory_lease=memory_lease,
            receipt_lease=receipt_lease,
            spawn=self.spawn,
        )

        _LIVE_HARNESSES.append(self)

    # ---- 线程 ------------------------------------------------------------

    def _spawn_inline(self, name: str, target) -> None:
        target()

    def spawn_thread(self):
        """真线程模式：返回一个 spawn 工厂，并把线程记进本 harness（便于 join）。"""

        def _spawn(name: str, target) -> None:
            thread = threading.Thread(target=target, name=name, daemon=True)
            self._threads.append(thread)
            thread.start()

        return _spawn

    def join_threads(self, timeout: float = 10.0) -> None:
        for thread in list(self._threads):
            thread.join(timeout)
        self._threads.clear()

    def stop(self) -> None:
        """用例收尾：停表（不再派发）→ join worker → **确定性销毁**服务对象。

        最后一步是必须的：PySide 的 QObject 在 Python 侧被循环 GC 时才析构，时机不定；
        带着已停表的 QTimer 一起被 GC 时，后续用例泵事件就可能撞上正在析构的对象
        （本机实测：跑完十几个 harness 之后，别的 Qt 用例在 QIcon 构造处 access violation）。
        收尾顺序与产品 `SchedulerService.stop()` 一致，只是多一步显式 delete。
        """
        try:
            self.service.stop(cause="app_exit")
        except Exception:  # noqa: BLE001 - 收尾失败不许连累后续用例
            pass
        self.join_threads()
        try:
            import shiboken6

            if shiboken6.isValid(self.service):
                shiboken6.delete(self.service)
        except Exception:  # noqa: BLE001
            pass

    def set_enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    # ---- 任务注入（直接走 schema，避免用私有字段拼形状） ------------------

    def add_task(self, *, title="测试任务", kind="at", schedule=None, action=None,
                 condition=None, catchup=None, allow_absent_egress=False,
                 character=DEFAULT_CHARACTER, now=None, tz=None,
                 harness_memory=False, host=None) -> dict:
        moment = now or self.clock()
        draft = {
            "title": title,
            "kind": kind,
            "schedule": schedule if schedule is not None else {
                "at_utc": timeline.format_iso_utc(moment + timedelta(seconds=60)),
            },
            "action": action if action is not None else {"class": "notify", "text": "喝水"},
            "character": character,
            "allow_absent_egress": bool(allow_absent_egress),
        }
        if condition is not None:
            draft["condition"] = condition
        if catchup is not None:
            draft["catchup"] = catchup
        task, code = model.build_task(draft, now=moment, existing=self.service.tasks(), tz=tz,
                                      harness_memory=harness_memory)
        assert code == "", f"建任务被拒：{code}"
        if host is not None:
            # `host_*` 是创建路径在 `build_task` 之后才盖上的字段（`host_operations._propose`），
            # 所以注入口也按同一顺序补：schema 先过，宿主身份后贴。
            task.update(host)
        assert self.store.commit_create(self.service.tasks(), task, self.service._state), "任务注入落盘失败"  # noqa: SLF001
        self.service._tasks.append(task)  # noqa: SLF001 - 用例直接注入定义
        return task


def notify_action(text: str = "喝水") -> dict:
    return {"class": "notify", "text": text}


#: `tool_action` 要补 `path` 默认值的工具（其余工具的 schema 里没有 `path`）。
_PATH_TOOLS = frozenset({"fs_read", "fs_list", "fs_write", "fs_edit", "fs_undo"})


def config_double_extra_attributes(fake, base_dir) -> list[str]:
    """测试替身比**真实** `Config` 多出来的属性名（同形守卫的公共实现）。

    来历是真实缺陷：假 `_Config` 自带 `.web_search`，而真实 `Config` 没有这个属性
    （联网设置挂在 `data["chat"]` 下，只经 `chat_settings()` 取得）。替身比真货更好用
    → 读到它的产品代码（`getattr(config, "web_search", None)`）在生产环境里永远拿到
    None，用例却一直绿着。

    用法：`assert config_double_extra_attributes(_Config(tmp), tmp) == []`。
    """
    from pet.config import Config

    def _names(target) -> set:
        names = set(vars(target))
        for cls in type(target).__mro__:
            if cls is object:
                continue
            names |= set(vars(cls))
        return {name for name in names if not name.startswith("__")}

    return sorted(_names(fake) - _names(Config(base=base_dir)))


#: 配置替身必须与真实 `Config` 读出同样结果的读口（同名不等于同义）。
_CONFIG_DOUBLE_READERS = ("get", "chat_settings")


def config_double_reader_divergence(fake, base_dir) -> list[str]:
    """替身与**真实** `Config` 在同一份配置数据上读出不同 → 差异描述（空表 = 一致）。

    来历是同形守卫查不出的第二种偏差：`_AcceptanceConfig.chat_settings` 曾经自己写了
    一份解析，读的是**整个** `self.data`，而真实 `Config.chat_settings()` 读
    `self.data["chat"]`。名字一样、属性名一样，`config_double_extra_attributes` 全绿，
    但给替身设 `data["chat"]["web_search"]["enabled"]=True` 时它照样读成"联网关闭"，
    于是"联网工具没挂上"这类真实缺陷在验收里永远看不见。

    判据是**行为**：把同一份 data 同时喂给两边，逐读口比结果。

    用法：`assert config_double_reader_divergence(fake, base) == []`。
    """
    from pet.config import Config

    states = (
        {},
        {"chat": {"web_search": {"enabled": False}}},
        {"chat": {"web_search": {"enabled": True}}},
        {"chat": {"web_search": {"enabled": True, "engine": "bing"}},
         "chat_agent_write_enabled": True},
    )
    real = Config(base=base_dir)
    problems: list[str] = []
    for state in states:
        fake.data = copy.deepcopy(state)
        real.data = copy.deepcopy(state)
        for name in _CONFIG_DOUBLE_READERS:
            reader = getattr(fake, name)
            try:
                got = reader("probe_key", None) if name == "get" else reader()
            except Exception as exc:  # noqa: BLE001 - 替身根本读不了也算偏差
                problems.append(f"{name}({state!r}) 替身抛 {type(exc).__name__}")
                continue
            want_reader = getattr(real, name)
            want = want_reader("probe_key", None) if name == "get" else want_reader()
            if _config_value(got) != _config_value(want):
                problems.append(
                    f"{name}({state!r})：替身读出 {_config_value(got)!r}，"
                    f"真 Config 读出 {_config_value(want)!r}")
    return problems


def _config_value(value):
    """读口返回值归一成可比形态：`ChatSettings` 这类对象按 `to_dict` 比。"""
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except TypeError:
            return repr(value)
    return value


def tool_action(tool: str = "fs_read", **args) -> dict:
    """工具动作草稿。

    `path` 只给**读/写工作区路径**的那几个工具补默认值：`memory_remember` /
    `web_search` 这类工具的 schema 里没有 `path`，替身顺手塞一个进去就是"用例在喂
    真实工具根本不认识的参数"——产品侧执行前的参数契约校验会（正确地）拒掉它。
    """
    payload = {"path": "notes.txt"} if tool in _PATH_TOOLS else {}
    payload.update(args)
    return {"class": "tool", "tool": tool, "args": payload}


def exec_action(recipe_id: str = "py_version", **params) -> dict:
    return {"class": "exec", "recipe_id": recipe_id, "params": dict(params)}


def every_task_schedule(period_s: int = 300) -> dict:
    """`every` 的 draft 计划：锚点由 `build_task` 按传入的 now 钉住（不许模型指定）。"""
    return {"period_s": int(period_s)}
