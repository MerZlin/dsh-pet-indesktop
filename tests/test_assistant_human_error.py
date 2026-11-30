# -*- coding: utf-8 -*-
"""错误句子的统一出口：用户读到人话 + 下一步，技术原文只进详情（2026-11-23）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` §5 P1）：14 处把 `{exc}` 直接拼进用户可见
句子——任务记录页会整行打出 `PermissionError: [WinError 5] …`，鱼群页会打出
`ConnectionRefusedError: [WinError 10061] …`。用户不认识这些字，也不知道下一步做什么；
而同一棵树里 `probe_copy` / `terminal_report` 是认真分档写的人话。

这一份钉两件事：

1. `human_error.text()` 对**各类真实异常**都给一句人话：不出现 `Error` / `Errno` /
   `[WinError` / 类名，非空、以句号收尾，并且可以带这一处知道的下一步；
   `human_error.detail()` 仍保留原文（排查不吞）。
2. **源码级守卫**：`pet/assistant/` 里任何把 `{exc}` / `{type(exc).__name__}` 拼进
   状态行、标签、提示、卡片正文的地方都是零（tooltip / detail 例外，那是渐进披露）。
"""

from __future__ import annotations

import errno
import os
import re

import pytest

from pet.assistant import human_error as h

ASSISTANT_DIR = os.path.join(os.path.dirname(__file__), "..", "pet", "assistant")

#: 上屏的调用点（技术原文只许出现在 `tooltip=` / `detail=` 这类渐进披露里）。
_ON_SCREEN_CALLS = (
    "_say(", "_set_state(", "setText(", "say_problem(", "_fail(",
    "_set_problem(", "status.setText(",
)
#: 这两个插值就是"把异常原文端上屏"的写法（`{reason}` / `{error}` 不在内：那几条是数据层
#: 已经写成中文的句子，残余的技术括注在 `skill_catalog` / `mcp_settings` 里，见报告"未做"）。
_BAD_INTERPOLATIONS = ("{exc}", "{type(exc).__name__}")


def _representative_exceptions():
    return [
        ConnectionRefusedError(10061, "由于目标计算机积极拒绝，无法连接。"),
        ConnectionResetError(10054, "连接被重置"),
        TimeoutError("timed out"),
        PermissionError(errno.EACCES, "denied"),
        OSError(errno.ENOSPC, "no space"),
        FileNotFoundError(errno.ENOENT, "gone"),
        IsADirectoryError(errno.EISDIR, "is a dir"),
        RuntimeError("boom"),
        ValueError("bad value"),
        KeyError("fishSchool"),
        # `harness_config` 会把底层异常包成 "TypeName: msg"
        _wrapped("ConnectionRefusedError: [WinError 10061] 由于目标计算机积极拒绝"),
        _wrapped("KeyError: 'fishSchool'"),
        # 本来就是中文人话的那几类
        _human("AiSettingsError", "设置没有通过校验：缺少工作区"),
        _human("HarnessUnavailable", "执行引擎端点属于另一个实例，没有用它"),
    ]


def _wrapped(message: str) -> Exception:
    class ConfigLinkDown(Exception):
        pass

    return ConfigLinkDown(message)


def _human(name: str, message: str) -> Exception:
    cls = type(name, (Exception,), {})
    return cls(message)


TECHNICAL = ("Error", "Errno", "WinError", "Traceback", "JsonRpc", "Exception",
             "ConfigLinkDown", "KeyError")


@pytest.mark.parametrize("exc", _representative_exceptions(),
                         ids=lambda exc: type(exc).__name__ + ":" + str(exc)[:24])
def test_every_exception_becomes_one_human_sentence(exc):
    said = h.text(exc)
    assert said.strip(), exc
    assert said.endswith("。"), said
    for token in TECHNICAL:
        assert token not in said, (token, said)


def test_the_sentence_can_carry_the_next_step_this_place_knows():
    said = h.text(ConnectionRefusedError(10061, "refused"), hint="再点一次保存")
    assert said == "连不上本机执行引擎；再点一次保存。"
    # 不给下一步就只说结论，不编一个动作
    assert h.text(PermissionError(errno.EACCES, "denied")) == "没有权限动这个位置。"


def test_a_chinese_human_exception_keeps_its_own_words():
    said = h.text(_human("AiSettingsError", "设置没有通过校验：缺少工作区"))
    assert said == "设置没有通过校验：缺少工作区。"


def test_the_raw_text_is_not_swallowed():
    exc = ConnectionRefusedError(10061, "由于目标计算机积极拒绝")
    assert "ConnectionRefusedError" in h.detail(exc)
    assert "10061" in h.detail(exc)


def test_config_side_failures_point_at_the_settings_service():
    said = h.for_config(ConnectionRefusedError(10061, "refused"), hint="切回来会重读")
    assert said == "读不到设置（本机设置服务这会儿没应答）；切回来会重读。"
    unsaved = h.for_config(RuntimeError("boom"), hint="再点一次", saving=True)
    assert unsaved == "设置没有保存（本机设置服务这会儿没应答）；再点一次。"


def test_no_call_site_puts_the_exception_text_on_screen():
    offenders: list[str] = []
    for name in sorted(os.listdir(ASSISTANT_DIR)):
        if not name.endswith(".py"):
            continue
        path = os.path.join(ASSISTANT_DIR, name)
        with open(path, encoding="utf-8") as handle:
            for number, line in enumerate(handle, 1):
                stripped = line.strip()
                if stripped.startswith("#") or "tooltip=" in line or "detail=" in line:
                    continue
                if not any(call in line for call in _ON_SCREEN_CALLS):
                    continue
                if any(token in line for token in _BAD_INTERPOLATIONS):
                    offenders.append(f"{name}:{number}: {stripped}")
    assert offenders == [], offenders


def test_the_helper_is_the_only_place_that_maps_errno():
    """`errno` 分档只有一份（别的地方不许再写一张表）。"""
    pattern = re.compile(r"errno\.(E[A-Z]+)")
    owners = set()
    for name in sorted(os.listdir(ASSISTANT_DIR)):
        if not name.endswith(".py"):
            continue
        with open(os.path.join(ASSISTANT_DIR, name), encoding="utf-8") as handle:
            text = handle.read()
        for hit in pattern.findall(text):
            owners.add((name, hit))
    assert {name for name, _hit in owners} <= {"human_error.py"}, sorted(owners)


# ---------------------------------------------------------------- 页面那一枚「重试」
def test_the_task_log_page_offers_a_real_retry_when_it_cannot_read(tmp_path, monkeypatch):
    """读不到记录：一句话 + 一枚能按的「重试」；按下去真的重读一次。"""
    import os as _os

    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from pet.assistant import task_log as task_log_mod
    from tests.test_assistant_panel import _FakeService, _pump_deferred
    from tests.test_assistant_settings_visual_spec import _open_settings_panel

    app = QApplication.instance() or QApplication([])
    panel = _open_settings_panel(tmp_path, 1440, 900)
    try:
        panel.open_task_log()
        app.processEvents()
        drawer = panel.task_log_drawer
        assert drawer is not None

        calls = {"count": 0}
        real_load = task_log_mod.load_day

        def boom(*args, **kwargs):
            calls["count"] += 1
            raise PermissionError(errno.EACCES, "denied")

        monkeypatch.setattr(task_log_mod, "load_day", boom)
        drawer.refresh()
        app.processEvents()
        said = drawer.error_label.text()
        assert said, "读不到要说出来"
        assert "PermissionError" not in said and "Errno" not in said, said
        assert not drawer.error_retry.isHidden(), "错误旁边要有能按的重试"
        assert drawer.error_retry.text() == task_log_mod.RETRY_TEXT

        loaded = {"ok": 0}

        def counting(*args, **kwargs):
            loaded["ok"] += 1
            return real_load(*args, **kwargs)

        monkeypatch.setattr(task_log_mod, "load_day", counting)
        drawer.error_retry.click()
        app.processEvents()
        assert loaded["ok"] == 1, "「重试」要真的重读一次"
        assert drawer.error_retry.isHidden(), "读回来了就收起错误与重试"
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ---------------------------------------------------------------- 鱼群那三条上屏通路（审查 #4）
class _FishClient:
    """鱼群页要的两份文档 + 可注入的失败（读 / 两份保存各一种）。"""

    def __init__(self, *, document, execution, load_error=None, save_error=None):
        self.document = document
        self.execution = execution
        self.load_error = load_error
        self.save_error = save_error
        self.saves = 0

    def load(self, namespace):
        from pet.assistant.ai_settings_client import PAGE_EXECUTION, PAGE_MODELS

        if self.load_error is not None and namespace == PAGE_MODELS:
            raise self.load_error
        from pet.assistant.ai_settings_client import Draft

        if namespace == PAGE_EXECUTION:
            return Draft(namespace, dict(self.execution), 4)
        return Draft(namespace, dict(self.document), 3)

    def save_with_receipt_retry(self, draft, attempts=2):
        self.saves += 1
        if self.save_error is not None:
            raise self.save_error
        raise AssertionError("这份用例只覆盖失败路径")


def _fish_document():
    from tests.test_assistant_fish_settings import _document

    document = _document()
    document["fishSchool"] = {"enabled": False, "roles": []}
    return document


def _fish_widget(client):
    from pet.assistant.fish_settings import FishSettingsWidget

    return FishSettingsWidget(
        client,
        credential_checker=lambda _doc: {},
        on_fix=lambda *a, **k: None)


TECHNICAL_IN_FISH = ("ConnectionRefusedError", "PermissionError", "RuntimeError",
                     "WinError", "Errno", "Traceback")


def test_the_fish_page_load_failure_is_human_text(tmp_path):
    """读不到鱼群配置：屏上是人话（+ 可继续动作），原文只进 tooltip/日志。"""
    exc = ConnectionRefusedError(10061, "[WinError 10061] 目标计算机积极拒绝")
    widget = _fish_widget(_FishClient(document=_fish_document(), execution={}, load_error=exc))
    try:
        said = widget.status.text()
        assert said.strip(), "读不到也要说一句"
        for token in TECHNICAL_IN_FISH:
            assert token not in said, (token, said)
        assert "再试" in said or "重试" in said or "切到别的页" in said, said
        assert "ConnectionRefusedError" in widget.status.toolTip(), (
            "原文要留得下（tooltip），不能被吞：%r" % widget.status.toolTip())
    finally:
        widget.widget.deleteLater()


def test_the_fish_save_failure_is_human_text(tmp_path):
    """两份文档保存失败：状态行不许出现异常类名/系统原文。"""
    exc = OSError(13, "denied")
    widget = _fish_widget(_FishClient(document=_fish_document(),
                                      execution={"workspace": {"workspaceId": "ws:one"}},
                                      save_error=exc))
    try:
        widget.school_switch.setChecked(True)
        widget.save()
        said = widget.status.text()
        assert said.strip()
        for token in TECHNICAL_IN_FISH:
            assert token not in said, (token, said)
        assert "保存" in said or "没写" in said, said
        assert "OSError" in widget.status.toolTip() or "Errno" in widget.status.toolTip(), (
            "原文进 tooltip：%r" % widget.status.toolTip())
    finally:
        widget.widget.deleteLater()


def test_the_fish_children_save_failure_is_human_text(tmp_path):
    """并行子任务上限那一半失败：同一套人话，不把 RuntimeError 端上屏。"""
    widget = _fish_widget(_FishClient(document=_fish_document(),
                                      execution={"workspace": {"workspaceId": "ws:one"}},
                                      save_error=RuntimeError("boom")))
    try:
        widget.children_combo.setCurrentIndex(max(0, widget.children_combo.count() - 1))
        widget.save()
        said = widget.status.text()
        for token in TECHNICAL_IN_FISH + ("boom",):
            assert token not in said, (token, said)
    finally:
        widget.widget.deleteLater()


def test_no_fish_status_line_formats_an_exception_directly():
    """源码级守卫：鱼群页不许再出现 `...：{exc}` / `FISH_READ_FAILED.format(error=exc)` 这类拼法。"""
    import os as _os

    path = _os.path.join(_os.path.dirname(__file__), "..", "pet", "assistant", "fish_settings.py")
    offenders = []
    with open(path, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            stripped = line.strip()
            if stripped.startswith("#") or "tooltip=" in line or "detail=" in line:
                continue
            if "_show_status(" in line and ("{exc}" in line or "{error}" in line):
                offenders.append(f"{number}: {stripped}")
            if "FISH_READ_FAILED" in line and "error=" in line and "human_error" not in line:
                offenders.append(f"{number}: {stripped}")
            if "保存失败：" in line and ("{exc}" in line or "{error}" in line):
                offenders.append(f"{number}: {stripped}")
    assert offenders == [], offenders


# ---------------------------------------------- 诊断的**生命周期**（复审第三轮 #4）
class _SlotClient:
    """按槽位注入失败：`load(PAGE_MODELS)` / `load(PAGE_EXECUTION)` / 两次保存。

    保存成功时返回一个真的 `SaveResult`（`committed=True`），因为"保存成功"正是复审点名
    的那一步：它不该把仍然成立的读取诊断一起清掉。
    """

    def __init__(self, *, document=None, execution=None,
                 models_load_error=None, execution_load_error=None,
                 save_error=None, fail_execution_load_times=0,
                 execution_load_always_fails=False):
        from tests.test_assistant_fish_settings import _document

        self.document = document if document is not None else _document()
        self.document["fishSchool"] = {"enabled": False, "roles": []}
        self.execution = execution or {"workspace": {"workspaceId": "ws:one"}}
        self.models_load_error = models_load_error
        self.execution_load_error = execution_load_error
        self.save_error = save_error
        self.fail_execution_load_times = int(fail_execution_load_times)
        #: 一直读不到（复审那个场景：保存虽然成功，子项那一路**并没有被解决**）。
        self.execution_load_always_fails = bool(execution_load_always_fails)

    def load(self, namespace):
        from pet.assistant.ai_settings_client import PAGE_EXECUTION, PAGE_MODELS, Draft

        if namespace == PAGE_EXECUTION:
            if self.execution_load_always_fails:
                raise self.execution_load_error or RuntimeError("一直读不到")
            if self.fail_execution_load_times > 0:
                self.fail_execution_load_times -= 1
                if self.execution_load_error is not None:
                    raise self.execution_load_error
            return Draft(namespace, dict(self.execution), 4)
        if self.models_load_error is not None:
            raise self.models_load_error
        return Draft(namespace, dict(self.document), 3)

    def save_with_receipt_retry(self, draft, attempts=2):
        from pet.assistant.ai_settings_client import SaveResult

        if self.save_error is not None:
            raise self.save_error
        return SaveResult(committed=True, namespace=draft.namespace, revision=9,
                          document=dict(draft.document), activation="applied")


def _fish_widget_slot(client):
    from pet.assistant.fish_settings import FishSettingsWidget

    return FishSettingsWidget(client, credential_checker=lambda _doc: {},
                              on_fix=lambda *a, **k: None)


def test_a_failed_children_read_stays_visible_after_a_successful_save(tmp_path):
    """复审点名的跨步场景：读子项失败 → 改一项并保存成功 → 原始诊断仍可查。"""
    from pet.assistant import fish_catalog  # noqa: F401  (保持与其它用例同一套 import)

    client = _SlotClient(
        execution_load_error=ConnectionRefusedError(10061, "[WinError 10061] 拒绝"),
        execution_load_always_fails=True)
    widget = _fish_widget_slot(client)
    try:
        assert "WinError 10061" in widget.status.toolTip(), widget.status.toolTip()
        assert "ConnectionRefusedError" not in widget.status.text()

        widget.school_switch.setChecked(True)
        widget.save()          # 两份都成功（保存成功会重读，但子项那一路仍然读不到）
        said = widget.status.text()
        assert "保存" in said or "已保存" in said, said
        assert "WinError 10061" in widget.status.toolTip(), (
            "保存成功把仍然成立的读取诊断一起清了：%r" % widget.status.toolTip())
        assert "ConnectionRefusedError" in widget.status.toolTip()
    finally:
        widget.widget.deleteLater()


def test_a_successful_reload_is_what_clears_the_read_diagnosis(tmp_path):
    """只有**真的重读成功**才清读取诊断（保存成功不算）。"""
    client = _SlotClient(
        execution_load_error=OSError(10061, "[WinError 10061] 拒绝"),
        fail_execution_load_times=1)       # 第一次读失败，之后能读到
    widget = _fish_widget_slot(client)
    try:
        assert "WinError 10061" in widget.status.toolTip()

        widget.reload(force=True)          # 真的重读一次（这回成功）
        assert "WinError" not in widget.status.toolTip(), widget.status.toolTip()
        assert widget.status.toolTip() == ""
    finally:
        widget.widget.deleteLater()


def test_a_save_failure_does_not_erase_or_borrow_the_read_diagnosis(tmp_path):
    """保存失败与读取失败各记各的 detail：两份原文都在，人话也不串。"""
    client = _SlotClient(
        execution_load_error=ConnectionRefusedError(10061, "[WinError 10061] 读不到子项"),
        fail_execution_load_times=1,
        save_error=PermissionError(13, "[Errno 13] 写不进去"))
    widget = _fish_widget_slot(client)
    try:
        widget.school_switch.setChecked(True)
        widget.save()                      # 保存失败
        tip = widget.status.toolTip()
        said = widget.status.text()
        assert "WinError 10061" in tip, tip
        assert "Errno 13" in tip, tip
        assert "ConnectionRefusedError" not in said and "PermissionError" not in said, said
    finally:
        widget.widget.deleteLater()
