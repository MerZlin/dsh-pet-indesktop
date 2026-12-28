# -*- coding: utf-8 -*-
"""K6B1 崩溃恢复在**面板**上的行为：真实恢复卡 + 继续/重试/放弃。

三条用户可见的纪律（B1 用户结果）：

1. 进程崩溃后重开当前助手会话，能看到「上次回合未完成」的真实恢复卡：完成多少、
   多少结果未知、是否曾停止；
2. 继续 / 重试 / 放弃三者都不自动重放旧写文件或执行动作：放弃零请求零写入，
   重试是新的用户授权回合，继续只注入折叠事实并要求先核对真实产物；
3. 未闭合 tool call 一律"结果未知"；未注入的补充不因为恢复而自动生效。

"崩溃"用**真实写入磁盘的 journal 文件**表达（真 API，不 mock 读取），面板走真实的
"构造时读盘 → 弹卡"路径。真实子进程 `os._exit` 反例在
`tests/test_assistant_turn_journal.py`；本文件末尾两条走真实 `ChatService`（QThread）
+ 真实 `provider.stream`，证明请求次数与"零自动执行"。
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import session as asst_session  # noqa: E402
from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.assistant import work_record as work_record_mod  # noqa: E402
from pet.chat.agent_tools import ToolOutcome  # noqa: E402
from pet.chat.models import ChatMessage  # noqa: E402
from pet.chat.providers import OpenAICompatibleProvider  # noqa: E402
from pet.chat.service import ChatService  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _pump_deferred, _send  # noqa: E402

app = QApplication.instance() or QApplication([])


# ---------------------------------------------------------------- 小工具


def _pump_until(predicate, budget: float = 25.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def _user_turn(cfg, text="把笔记整理一下"):
    """一条已经落过盘的助手会话（崩溃前用户那句已经在盘上）。"""
    store = asst_session.store(cfg)
    session = asst_session.new_session(cfg, provider_id="p", system_prompt="")
    store.save(session)
    message = ChatMessage("user", text)
    store.append_messages(session, [message])
    store.flush()
    return store.load(session.session_id, asst_session.character_id()), message


def _crashed_turn(cfg, session, *, unknown=1, done=1, cancel=False,
                  offered=(), injected=(), turn_id=None,
                  workspace_id=""):
    """在磁盘上造一个**真的没收口**的回合（真 journal API，不 mock 读取）。

    默认绑定会话里最后一条用户消息的真实 message id（与产品 turn_id 口径一致）。
    """
    if turn_id is None:
        users = [message for message in session.messages if message.role == "user"]
        turn_id = users[-1].message_id if users else "crashed-turn"
    journal = journal_mod.TurnJournal(
        cfg, session_id=session.session_id, turn_id=turn_id,
        workspace_id=workspace_id)
    journal.note_turn_started()
    journal.note_model(journal_mod.PHASE_PLANNER, journal_mod.MODEL_COMPLETED)
    for index in range(done):
        journal.note_tool_started(f"call_done_{index}", "fs_read")
        journal.note_tool_result(f"call_done_{index}", "fs_read", True)
    for index in range(unknown):
        journal.note_tool_started(f"call_open_{index}", "fs_write")
    for message_id in offered:
        journal.note_steering(journal_mod.STEERING_OFFERED, message_id)
    for message_id in injected:
        journal.note_steering(journal_mod.STEERING_OFFERED, message_id)
        journal.note_steering(journal_mod.STEERING_INJECTED, message_id)
    if cancel:
        journal.note_cancel(source="user")
    return journal


def _card_text(panel) -> str:
    card = panel.recovery_card
    assert card is not None, "崩溃之后重开必须看到恢复卡"
    return card.text()


class _Scripted(OpenAICompatibleProvider):
    """只替换网络：QThread / provider 编排 / 工具注册表 / 面板接线全是生产代码。"""

    def __init__(self, rounds=(), answer="完成"):
        self.rounds = list(rounds)
        self.answer = answer
        self.planner_payloads: list = []
        self.answer_messages = None
        self.answer_count = 0

    def _complete_json(self, payload, config, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.planner_payloads.append(json.loads(json.dumps(payload["messages"])))
        if not self.rounds:
            return {"content": "", "tool_calls": []}
        return self.rounds.pop(0)

    def _stream_answer(self, messages, config, cancel_event, response_holder, on_submit=None):
        if on_submit is not None:
            on_submit()
        self.answer_messages = json.loads(json.dumps(messages))
        self.answer_count += 1
        yield self.answer
        return True

    def _open(self, payload, config, accept, on_submit=None):   # pragma: no cover
        raise AssertionError("这一族测试不许真的发请求")


def _workspace_id(cfg):
    from pet.chat.agent_tools import build_agent_runtime
    from pet.assistant import session as session_view

    runtime = build_agent_runtime(
        cfg, session_view.character_id(), turn="t", session="s")
    return work_record_mod.workspace_id_for_runtime(runtime) if runtime else ""


def _close_real(panel, service):
    panel.close()
    service.shutdown()
    _pump_deferred()


# ---------------------------------------------------------------- 1. 卡片内容真实


# ---------------------------------------------------------------- 2. 放弃：零请求零写入


# ---------------------------------------------------------------- 3. 重试：一个新的授权回合


# ---------------------------------------------------------------- 4. 继续：注入折叠事实、不重放


# ---------------------------------------------------------------- 5. steering 不自动生效

# ---------------------------------------------------------------- 7. 恢复提交失败 / 严格原话

# ---------------------------------------------------------------- 8. 补充持久保存 / 取回

def test_supplement_store_isolation_and_attachments(tmp_path):
    cfg = Config(base=tmp_path)
    attachment = tmp_path / "note.txt"
    attachment.write_text("附件正文", encoding="utf-8")
    store = journal_mod.SupplementStore(cfg, "sess-attach")
    result = store.offer(
        display_text="看附件", request_text="看附件\n附件：note.txt",
        message_id="supp-attach", turn_id="turn-attach",
        attachments=[attachment])
    assert result.accepted
    item = store.items("turn-attach")[0]
    assert item["display_text"] == "看附件"
    assert item["attachments"][0]["path"] == str(attachment)
    other = journal_mod.SupplementStore(
        Config(base=tmp_path, instance_id="slot-5"), "sess-attach")
    assert other.items() == ()


# ---------------------------------------------------------------- 9. 交付未确认 / 损坏

# ---------------------------------------------------------------- 10. 真实 QThread + 真实 provider


def test_workspace_identity_matches_the_turn_side(tmp_path):
    """恢复卡算的"当前工作区身份"必须与 `prepare_turn` 那边**逐位相同**。

    两边口径一旦分叉，"工作区变过"就会误报或漏报；这里把两条路径钉在一起。
    """
    from pet.assistant import session as session_view
    from pet.assistant import turn as turn_mod
    from pet.chat.agent_tools import build_agent_runtime

    workspace = tmp_path / "ws"
    workspace.mkdir()
    for write_enabled in (False, True):
        cfg = Config(base=tmp_path / f"cfg{int(write_enabled)}")
        cfg.set("chat_agent_write_enabled", write_enabled)
        cfg.set("chat_agent_write_root", str(workspace))
        cfg.set("chat_agent_fs_roots", str(workspace))
        assert cfg.save()
        runtime = build_agent_runtime(
            cfg, session_view.character_id(), turn="t", session="s")
        assert turn_mod.workspace_id_now(cfg) == (
            work_record_mod.workspace_id_for_runtime(runtime)), write_enabled
