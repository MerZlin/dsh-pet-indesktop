# -*- coding: utf-8 -*-
"""状态行 / 细头工作区那一格的**事实层**（`pet/assistant/status_facts.py`）。

面板原来在 `refresh_status` 里就地拼这些字（模型前缀、悬停依据、执行提示），
在 `_sync_workspace_row` 里就地决定"哪个控件放哪句、什么时候藏、路径行多宽"。
本文件钉住抽出来的那一层：

1. 三个开关（工具 / 写 / 执行）的**每一种组合**下，屏上那句话与悬停依据说的是同一份
   事实——没有"关掉了还承诺"的段落，也没有"开着却说只读"的段落；
2. 模型没配置时不留一个悬空的 `" · " / "模型 "` 前缀，行里只剩能力事实；
3. 长文案**不被截断**：模型名、目录短名、绝对路径都逐字出来（截断由布局省略负责，
   事实层不许提前砍）；有上限的只是浮层路径行的**宽度**，不是文字；
4. 这一层零 Qt：`apply_to` 只调鸭子类型的 setter，所以没有 QApplication 也能测。

不建 QApplication：本文件只跑纯函数（控件用记录用的替身）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pet.assistant import status_facts as facts_mod
from pet.assistant import turn as turn_mod
from pet.config import Config


class _FakeWidget:
    """只记录最后一次写入的替身（`apply_to` 是鸭子类型的 setter 宿主）。"""

    def __init__(self) -> None:
        self.text = ""
        self.visible = None
        self.tooltip = ""
        self.cursor = None
        self.minimum_width = None
        self.accessible_name = ""

    def setText(self, text) -> None:  # noqa: N802 - 复刻 Qt 接口
        self.text = str(text)

    def text(self) -> str:
        return self.text

    def setVisible(self, visible) -> None:  # noqa: N802 - 复刻 Qt 接口
        self.visible = bool(visible)

    def setToolTip(self, text) -> None:  # noqa: N802 - 复刻 Qt 接口
        self.tooltip = str(text)

    def setCursorPosition(self, position) -> None:  # noqa: N802 - 复刻 Qt 接口
        self.cursor = int(position)

    def setMinimumWidth(self, width) -> None:  # noqa: N802 - 复刻 Qt 接口
        self.minimum_width = int(width)

    def setAccessibleName(self, name) -> None:  # noqa: N802 - 复刻 Qt 接口
        self.accessible_name = str(name)


@pytest.fixture
def no_exec_runtime(monkeypatch):
    """进程里那个执行器单例置空：否则"待重启"会随用例顺序漂移。"""
    monkeypatch.setattr("pet.chat.exec_runtime.peek_exec_runtime", lambda: None)


def _config(tmp_path, **keys) -> Config:
    config = Config(base=tmp_path)
    for key, value in keys.items():
        config.set(key, value)
    return config


def _workspace(tmp_path, name="项目") -> Path:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    return root


def _switches(config) -> tuple:
    return turn_mod.capability_facts(config)


# ---------------------------------------------------------------- 0. 零 Qt

def test_the_facts_layer_imports_no_qt():
    """纯函数层：`apply_to` 走鸭子类型，所以这一层不 import PySide6。"""
    source = Path(facts_mod.__file__).read_text(encoding="utf-8")
    assert "PySide6" not in source, "status_facts 引入了 Qt，破坏纯函数层定位"
    assert "from . import theme" not in source, "事实层不该为了排版去读 theme"


# ---------------------------------------------------------------- 1. 三开关组合

COMBINATIONS = [(tools, write, exec)
                for tools in (True, False)
                for write in (True, False)
                for exec in (True, False)]


@pytest.mark.parametrize("tools,write,exec_", COMBINATIONS)
def test_every_switch_combination_says_only_what_is_true(
        tmp_path, no_exec_runtime, tools, write, exec_):
    root = _workspace(tmp_path)
    config = _config(
        tmp_path,
        chat_agent_tools=tools,
        chat_agent_write_enabled=write,
        chat_agent_exec=exec_,
        chat_agent_write_root=str(root),
    )
    capabilities = _switches(config)
    assert (capabilities.tools, capabilities.write, capabilities.exec) == (
        tools, write, exec_)

    line = facts_mod.status_line(config)
    row = facts_mod.workspace_row(config, advance=100)

    # 工具关掉是这一行**唯一**会说的能力事实；开着就不许出现"已关闭"。
    assert ("工具已关闭" in line.text) is (not tools), line.text
    # 模型 tooltip 只回答模型；权限后果由顶栏权限选择器解释，不在这里重复。
    assert facts_mod.ASK_EACH_TIME_HINT not in line.tooltip, line.tooltip
    assert facts_mod.FULL_TRUST_HINT not in line.tooltip, line.tooltip
    # 免确认徽标更不能在能力关掉时冒出来（说了就是承诺做不到的事）。
    assert line.exec_badge is False
    # 写能力决定"路径行/那一格"存不存在；关掉时事实行说的是"只读"这句真话。
    assert row.path_visible is write
    assert bool(row.label) is write
    assert ("只读" in row.fact_text) is (not write), row.fact_text


def test_tools_off_also_drops_the_exec_hint_even_with_exec_still_on(
        tmp_path, no_exec_runtime):
    """总开关关掉 = 没有运行环境：执行那一项留在配置里也不算数。"""
    config = _config(tmp_path, chat_agent_tools=False, chat_agent_exec=True)
    line = facts_mod.status_line(config)
    assert line.text.endswith("工具已关闭"), line.text
    assert facts_mod.ASK_EACH_TIME_HINT not in line.tooltip, line.tooltip
    assert facts_mod.FULL_TRUST_HINT not in line.tooltip, line.tooltip
    assert line.exec_badge is False


def test_a_fully_trusted_exec_keeps_model_tooltip_and_authorisation_fact_separate(tmp_path):
    """完全授权仍由 exec_badge 报告；模型 tooltip 不兼任权限说明书。"""
    config = _config(tmp_path, chat_agent_tools=True, chat_agent_exec=True,
                     chat_agent_exec_trust_mode="always")
    config.save()
    line = facts_mod.status_line(config)
    assert line.tooltip == f"当前模型：{config.chat_settings().active_config.model}"
    assert facts_mod.FULL_TRUST_HINT not in line.tooltip, line.tooltip
    assert facts_mod.ASK_EACH_TIME_HINT not in line.tooltip, line.tooltip
    assert line.exec_badge is True


# ---------------------------------------------------------------- 2. 模型未配置

def test_an_unconfigured_model_leaves_no_dangling_separator(tmp_path, no_exec_runtime):
    """模型空着时仍有明确空态；工作区依据留在工作区选择器事实里。"""
    config = _config(tmp_path)
    settings = config.chat_settings()
    settings.active_config.model = ""
    config.set_chat_settings(settings)
    assert not config.chat_settings().active_config.model

    line = facts_mod.status_line(config)
    assert line.text == "", repr(line.text)
    assert line.tooltip == "尚未配置模型"
    assert "写入根" in facts_mod.workspace_row(config).detail


def test_a_configured_model_leads_the_line_and_the_tooltip(tmp_path, no_exec_runtime):
    config = _config(tmp_path)
    model = config.chat_settings().active_config.model
    assert model, "出厂配置必须有一个模型名，否则这条用例没在测它以为的东西"
    line = facts_mod.status_line(config)
    assert line.text == model, line.text
    assert line.tooltip == f"当前模型：{model}"


# ---------------------------------------------------------------- 3. 长文案

def test_long_text_is_never_elided_by_the_facts_layer(tmp_path, no_exec_runtime):
    """事实层不许提前砍字：省略是布局的事（文案在这里必须逐字完整）。"""
    long_model = "model-" + "x" * 240
    long_dir = "很长的目录名" + "y" * 60
    root = _workspace(tmp_path, long_dir)
    config = _config(tmp_path, chat_agent_write_root=str(root))
    settings = config.chat_settings()
    settings.active_config.model = long_model
    config.set_chat_settings(settings)

    line = facts_mod.status_line(config)
    assert long_model in line.text, line.text[:80]
    assert "…" not in line.text and "..." not in line.text, line.text

    row = facts_mod.workspace_row(config, advance=10_000)
    assert str(root) == row.path_text, row.path_text
    assert "…" not in row.path_text, row.path_text
    assert long_dir in row.label, row.label
    assert "…" not in row.label, row.label
    # 绝对路径同样整条进悬停依据（用户核对权限看的就是它）。
    assert str(root) in row.detail, row.detail


def test_the_path_row_width_is_capped_while_the_text_stays_whole(
        tmp_path, no_exec_runtime):
    """有上限的只是浮层路径行的**宽度**（封顶 420），不是那行文字。"""
    long_dir = "路径" + "z" * 90
    root = _workspace(tmp_path, long_dir)
    config = _config(tmp_path, chat_agent_write_root=str(root))

    narrow = facts_mod.workspace_row(config, advance=1)
    assert narrow.path_min_width == facts_mod.PATH_MIN_PX, narrow.path_min_width
    wide = facts_mod.workspace_row(config, advance=10_000)
    assert wide.path_min_width == facts_mod.PATH_MAX_PX, wide.path_min_width
    assert wide.path_text == str(root), wide.path_text


# ---------------------------------------------------------------- 4. apply_to

def test_apply_to_writes_the_three_widgets_without_touching_qt(
        tmp_path, no_exec_runtime):
    """三个控件各拿到自己那份文字/可见性；传 None 的那一格直接跳过。"""
    root = _workspace(tmp_path)
    config = _config(tmp_path, chat_agent_write_root=str(root))
    row = facts_mod.workspace_row(config, advance=200)

    edit, button, fact = _FakeWidget(), _FakeWidget(), _FakeWidget()
    row.apply_to(edit=edit, button=button, fact=fact)
    assert edit.text == str(root), edit.text
    assert edit.visible is True
    assert edit.minimum_width == row.path_min_width, edit.minimum_width
    assert edit.cursor == 0
    assert button.text == row.label, button.text
    assert button.visible is bool(row.label)
    assert fact.text == row.fact_text, fact.text
    assert fact.visible is (row.fact_text != "")
    # 三处悬停依据是同一句话（同一份事实，不许各说一套）
    assert edit.tooltip == button.tooltip == fact.tooltip == row.detail

    # 只传其中一个：其余两格不许被这次调用碰到
    only_edit = _FakeWidget()
    row.apply_to(edit=only_edit)
    assert only_edit.text == str(root)
    assert only_edit.tooltip == row.detail


def test_apply_exec_badge_only_touches_the_badge_when_it_exists():
    """徽标写入器：给了控件就写，没给就跳过（构造早期那枚控件还没建）。"""
    badge = _FakeWidget()
    facts_mod.apply_exec_badge(badge, True)
    assert badge.visible is True
    facts_mod.apply_exec_badge(badge, False)
    assert badge.visible is False
    facts_mod.apply_exec_badge(None, True)  # 不许炸


def test_read_only_config_leaves_the_path_row_empty_and_hidden(
        tmp_path, no_exec_runtime):
    """没有写权限时不编一个路径出来：路径行是空的、藏起来的，事实行说实话。"""
    root = _workspace(tmp_path)
    config = _config(tmp_path, chat_agent_write_enabled=False,
                     chat_agent_write_root=str(root))
    row = facts_mod.workspace_row(config, advance=200)

    edit, button, fact = _FakeWidget(), _FakeWidget(), _FakeWidget()
    row.apply_to(edit=edit, button=button, fact=fact)
    assert edit.text == "", edit.text
    assert edit.visible is False
    assert edit.minimum_width is None, "路径空着就不该给它一个最小宽度"
    assert button.text == "" and button.visible is False
    assert "只读" in fact.text, fact.text
    assert fact.visible is True
