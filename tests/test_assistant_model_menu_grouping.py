# -*- coding: utf-8 -*-
"""顶栏模型菜单：跨连接按连接分组，同名的两个模型选得中彼此；冲突自动重读（2026-11-23）。

用户口径（`USER-EXPERIENCE-AUDIT-2026-11-23.md` §6 P1）：F2 之后多连接是常态，两条连接
各有一个同名模型时，菜单里是两行一模一样的字——选错的那一个不只是换模型，是换密钥与换
计费。而且冲突时菜单让用户"重新打开菜单"，那一步产品自己就能做。
"""

from __future__ import annotations

import copy
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import model_switcher  # noqa: E402
from pet.assistant.ai_settings_client import PAGE_MODELS  # noqa: E402

app = QApplication.instance() or QApplication([])


def _pump(times: int = 4) -> None:
    for _ in range(times):
        app.processEvents()


class Connection:
    """`config.get` / `config.patch` 的最小实现；`conflict_once` 让第一次提交冲突。"""

    def __init__(self, document, *, conflict_once: bool = False):
        self.document = copy.deepcopy(document)
        self.revision = 7
        self.conflict_once = conflict_once
        self.patches = 0

    def call(self, method, params=None):
        payload = dict(params or {})
        if method == "config.schema":
            return {"schemaVersion": "pet-config-v1", "protocols": ["openai_chat"],
                    "namespaces": [], "execTierByWorkspace": []}
        if method == "config.get":
            return {"kind": "config.get", "namespace": PAGE_MODELS, "present": True,
                    "revision": self.revision, "document": copy.deepcopy(self.document)}
        if method == "config.patch":
            self.patches += 1
            if self.conflict_once:
                self.conflict_once = False
                self.revision += 1           # 另一个窗口先写了一次
                return {"kind": "config.patch.conflict", "namespace": PAGE_MODELS,
                        "currentRevision": self.revision,
                        "currentDocument": copy.deepcopy(self.document),
                        "draft": copy.deepcopy(payload.get("patch") or {}),
                        "differences": [{"path": "assistantModelRef", "kind": "other"}]}
            self.document = copy.deepcopy(payload.get("patch") or {})
            self.revision += 1
            return {"kind": "config.patch", "namespace": PAGE_MODELS, "committed": True,
                    "activation": "nextTurn", "revision": self.revision,
                    "document": copy.deepcopy(self.document)}
        raise AssertionError(f"unexpected {method}")


def _document():
    return {
        "connections": [
            {"connectionId": "conn:main", "label": "主连接", "protocol": "openai_chat",
             "baseUrl": "https://main.example.invalid/v1", "credentialRef": "provider/main",
             "models": [{"id": "gpt-6.2-sol", "facts": {}},
                        {"id": "deepseek-v4-flash", "facts": {}}]},
            {"connectionId": "conn:work", "label": "力工连接", "protocol": "openai_chat",
             "baseUrl": "https://work.example.invalid/v1", "credentialRef": "provider/work",
             "models": [{"id": "gpt-6.2-sol", "facts": {}}]},
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "deepseek-v4-flash"},
    }


class Panel:
    """只要两件东西：`config` 与状态行。"""

    def __init__(self, connection):
        from pet.assistant.harness_config import HarnessConfigLink
        from pet.config import Config

        self.config = Config(base=None)
        self.connection = connection
        self._config_link = lambda: HarnessConfigLink(lambda: connection)
        self.states: list[str] = []
        self.refreshed = 0

    def _set_state(self, text, **_kwargs):
        self.states.append(text)

    def refresh_status(self):
        self.refreshed += 1


def _menu(panel):
    from PySide6.QtWidgets import QMenu

    menu = QMenu()
    model_switcher.populate(panel, menu)
    return menu


def test_each_connection_is_a_group_and_every_row_carries_its_source():
    panel = Panel(Connection(_document()))
    menu = _menu(panel)
    try:
        sections = [action.text() for action in menu.actions()
                    if action.isSeparator() and action.text()]
        # 前两段是连接分组；第三段是模型行之后的「思考档位」（顶栏选档位，2026-11-24）。
        assert sections == ["主连接", "力工连接", model_switcher.REASONING_EFFORT_SECTION], [
            (a.text(), a.isEnabled()) for a in menu.actions()]
        labels = [action.text() for action in menu.actions()
                  if action.isEnabled() and action.text() not in ("管理模型…",)]
        assert "主连接 · gpt-6.2-sol" in labels, labels
        assert "力工连接 · gpt-6.2-sol" in labels, labels
        assert len([label for label in labels if label.endswith("gpt-6.2-sol")]) == 2
    finally:
        menu.deleteLater()


def test_choosing_the_same_model_id_on_another_connection_switches_that_connection():
    connection = Connection(_document())
    panel = Panel(connection)
    menu = _menu(panel)
    try:
        target = next(action for action in menu.actions()
                      if action.text() == "力工连接 · gpt-6.2-sol")
        target.trigger()
        _pump()
        assert connection.document["assistantModelRef"]["connectionId"] == "conn:work"
        assert connection.document["assistantModelRef"]["modelId"] == "gpt-6.2-sol"
        assert panel.states and "已切换" in panel.states[-1], panel.states
    finally:
        menu.deleteLater()


def test_a_conflict_is_healed_in_one_go_instead_of_asking_the_user_to_reopen():
    connection = Connection(_document(), conflict_once=True)
    panel = Panel(connection)
    menu = _menu(panel)
    try:
        target = next(action for action in menu.actions()
                      if action.text() == "力工连接 · gpt-6.2-sol")
        target.trigger()
        _pump()
        assert connection.patches == 2, "冲突之后要自己重读一次再提交"
        assert connection.document["assistantModelRef"]["connectionId"] == "conn:work"
        assert not any("重新打开菜单" in state for state in panel.states), panel.states
        assert any("已切换" in state for state in panel.states), panel.states
    finally:
        menu.deleteLater()
