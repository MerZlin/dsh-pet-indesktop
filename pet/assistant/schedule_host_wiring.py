# -*- coding: utf-8 -*-
"""scheduleHost 接线里**不需要 Qt** 的那一半（headless 也会走到）。

桥本身（`harness_schedule_host._Bridge` / `_Binding`）是 Qt 对象，只在桌宠窗口里存在；
但 `HarnessAssistant` 起连接、收连接、读 supervisor 选项这三处都要问一句"这台宿主有没有
调度器、要不要声明这个能力"——它们是纯数据/属性访问，却原来和桥住在同一个模块，
于是 `python -m pet --agent ...` 打一次连接就把整条 PySide6 拉进了 headless 进程
（headless 的契约是"连 PySide6 都不导入"，见 `tests/test_agent_headless.py`）。

这一格负责 supervisor 选项、连接注册、按回合转发和明确拒绝，以及撤销回合归属。
归属仍由 `services.scheduler.assembly_for` 说（谁是这份配置的产品壳）；连接级的能力声明
见 `supervisor_options`，它读的是同一份产品事实，不另造一个调度器判据。

能力分两层：`plan-revision-v1` 是每条产品连接都要协商的引擎能力（缺了它，真实
`session.submit` 回执里的 `deliveryStatus` / `planRevision` 会被服务端剥掉），与调度器
开关无关；`scheduleHost.v1` 仍只在"这份连接所属的宿主能回答调度请求"时声明。
"""
import logging
from collections import deque
from threading import Lock

from ..harness_client.errors import HarnessClientError
from ..harness_client.schedule_host import FEATURE
from ..scheduler.actions import _spawn
from ..services.scheduler import assembly_for
from . import live_panels

log = logging.getLogger(__name__)
_refusal_lock = Lock()
_refusals = deque()
_refusal_running = False
PLAN_REVISION_FEATURE = "plan-revision-v1"
_CONNECTION_FEATURES = (PLAN_REVISION_FEATURE,)


def _client_kwargs(*, schedule_host: bool):
    """连接级 `client_kwargs` 的唯一装配点：基础能力 + 可选的 scheduleHost。"""
    names = _CONNECTION_FEATURES + ((FEATURE,) if schedule_host else ())
    features = tuple({"name": name, "required": False} for name in names)
    return {"client_kwargs": {"features": features}}


def _declares_schedule_host(config) -> bool:
    if assembly_for(config) is not None:
        return True
    return (config is not None and bool(config.get("scheduler_enabled", False))
            and live_panels.has_panel_for(config))


def supervisor_options(config):
    """统一声明本连接的能力：`plan-revision-v1` 无条件，`scheduleHost.v1` 按宿主判据。

    两件事分开：能不能声明（连接级协商）与这一轮谁来服务（`bind_turn` 在提交时
    核验 `assembly_for` 和面板）。完整应用里 `AppShell.__init__` 先装配调度器族，
    `assembly_for` 从那一刻起为真；但面板单独构造时（真实旅程、以及任何"连接先于
    调度器族"的宿主），`AssistantPanel.__init__` 的 `refresh_sessions()` 当场就建
    连接——那时 `assembly_for` 还是 `None`，若只按它判断，HELLO 永远不会声明这个能力，
    引擎这一轮的工具表里也就永远没有 `schedule.create`。所以第二个判据是同一份
    产品意图：**本宿主**有一个产品面板（`has_panel_for` 按 `config.dir` 对身份），
    且 `scheduler_enabled` 为真。headless 没有面板，不声明 `scheduleHost.v1`（它没有
    能回答 `scheduleHost.request` 的宿主）；别的宿主开着面板也不算——声明按连接走，
    不属于这条连接的面板答不了它的请求。
    """
    return _client_kwargs(schedule_host=_declares_schedule_host(config))


def connect(config, client):
    """连上之后把宿主这一侧的 scheduleHost 入口交给这条连接（没有桥就只挂号）。"""
    hello = getattr(client, "hello", None)
    if hello is None or FEATURE not in hello.features_accepted:
        return
    client.set_schedule_host_handler(_forward)
    bridge = getattr(assembly_for(config), "_schedule_host_bridge", None)
    if bridge is not None:
        bridge._post("ready", client)


def _forward(request):
    turn = request.owner
    binding = getattr(turn, "_schedule_binding", None)
    if binding is None:
        refuse_unbound(turn.client, request)
    else:
        binding.forward(turn.client, request)


def refuse_unbound(client, request):
    global _refusal_running
    if not client.schedule_host_is_current(request):
        return
    with _refusal_lock:
        _refusals.append((client, request))
        if _refusal_running:
            return
        _refusal_running = True
        try:
            _spawn("assistant-schedule-unbound", _send_refusals)
        except (RuntimeError, OSError):
            _refusal_running = False
            _refusals.clear()
            log.exception("无法启动定时宿主拒绝回执工作线程：%s", request.correlation_id)


def _send_refusals():
    global _refusal_running
    while True:
        with _refusal_lock:
            if not _refusals:
                _refusal_running = False
                return
            client, request = _refusals.popleft()
        if not client.schedule_host_is_current(request):
            continue
        try:
            if not client.respond_schedule_host(request, {"status": "invalid", "code": "host_not_bound"}):
                log.warning("未确认定时宿主拒绝回执：%s", request.correlation_id)
        except (HarnessClientError, OSError):
            log.warning("定时宿主拒绝回执发送失败：%s", request.correlation_id, exc_info=True)


def withdraw_turn(assistant, client):
    """这一轮不再由本宿主服务：把连接上的 owner 撤销（`ref` 里的回合可能已经没了）。"""
    turn = assistant._schedule_turn()
    if turn is not None and turn.client is client:
        client.revoke_schedule_owner(turn)
