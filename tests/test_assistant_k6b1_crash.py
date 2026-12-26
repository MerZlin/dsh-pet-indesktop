# -*- coding: utf-8 -*-
"""K6B1 真实崩溃证据：走真实 AssistantPanel / ChatService / provider 接缝。

这里的子进程不是手工写 journal：它们启动真实面板与真实 ChatService（QThread），
用真实 provider 的 `_open` 提交补充，或在 GUI `_on_finished` 的交付窗口直接终止进程。
父进程只读回磁盘上的会话 / journal，验证"正文可取回、交付未确认、不自动重放"。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import turn_journal as journal_mod  # noqa: E402
from pet.config import Config  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]


def _run_child(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    script = tmp_path / "k6b1_crash_child.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    cfg = tmp_path / "cfg"
    meta = tmp_path / "crash-meta.json"
    completed = subprocess.run(
        [sys.executable, str(script), str(REPO_ROOT), str(cfg), str(tmp_path),
         str(meta)],
        capture_output=True, text=True, timeout=120,
        env={
            **os.environ,
            "QT_QPA_PLATFORM": "offscreen",
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    return completed


_HEAD = """
import json, os, sys, time
repo, cfg_dir, tmp, meta = sys.argv[1:5]
sys.path.insert(0, repo)
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
from PySide6.QtWidgets import QApplication
app = QApplication.instance() or QApplication([])
from pet.assistant import panel as asst_panel
from pet.assistant import turn_journal as tj
from pet.chat.providers import OpenAICompatibleProvider
from pet.chat.service import ChatService
from pet.config import Config
cfg = Config(base=cfg_dir)

# 崩溃子进程在 Windows 上必须用内核级终止：`os._exit` 走 `_exit` → `ExitProcess`，会给
# 每个已加载 DLL 发 `DLL_PROCESS_DETACH`，在途 QThread/worker 的析构就挂在这条用户态
# teardown 上（偶发 `0xC0000005`）。`os.kill(os.getpid(), code)` 在 Windows 上走
# `TerminateProcess`，不做任何 teardown，退出码原样是 code；POSIX 上同一次调用是"发信号"，
# 退出码会变成负的信号号（SIGBUS/SIGEMT = 7），所以只有 Windows 走这条路。
def _die(code):
    if sys.platform == 'win32':
        os.kill(os.getpid(), code)
    else:
        os._exit(code)
"""


_OFFER_CRASH = _HEAD + """
class Blocking(OpenAICompatibleProvider):
    def _complete_json(self, payload, config, response_holder, on_submit=None):
        time.sleep(60)
        return {'content':'', 'tool_calls':[]}
    def _stream_answer(self, *args, **kwargs):
        time.sleep(60)
        return False
        yield 'never'

attachment = os.path.join(tmp, 'attachment-note.txt')
open(attachment, 'w', encoding='utf-8').write('受控附件正文')
service = ChatService(provider=Blocking())
panel = asst_panel.AssistantPanel(cfg, service=service)
panel.set_input_text('主回合')
panel.send_message()
deadline = time.time() + 15
while not panel._busy and time.time() < deadline:
    app.processEvents(); time.sleep(0.01)
session_id = panel.session.session_id
turn_id = panel._steering_turn_id
panel.attachments.add_attachments([attachment])
panel.set_input_text('崩溃前打的那句补充')
panel.send_message(steer=True)   # 忙时插话（W9-UX §4：显式入口）
for _ in range(100):
    app.processEvents(); time.sleep(0.005)
    if panel._steering_pending:
        break
message_id = next(iter(panel._steering_pending))
open(meta, 'w', encoding='utf-8').write(json.dumps({
    'session_id': session_id, 'turn_id': turn_id, 'message_id': message_id,
    'attachment': attachment,
}))
_die(7)
"""


_COMMIT_CRASH = _HEAD + """
import threading
gate = threading.Event()
committed = threading.Event()

class CommitThenHang(OpenAICompatibleProvider):
    def _complete_json(self, payload, config, response_holder, on_submit=None):
        gate.wait(15)
        return self._open(payload, config, 'application/json', on_submit=on_submit)
    def _open(self, payload, config, accept, on_submit=None):
        # 真实提交接缝：on_submit 成功之后一个字节都还没发；随后主线程立刻终止进程。
        if on_submit is not None:
            on_submit()
        committed.set()
        time.sleep(30)
    def _stream_answer(self, *args, **kwargs):
        return False
        yield 'never'

service = ChatService(provider=CommitThenHang())
panel = asst_panel.AssistantPanel(cfg, service=service)
panel.set_input_text('主回合')
panel.send_message()
deadline = time.time() + 15
while not panel._busy and time.time() < deadline:
    app.processEvents(); time.sleep(0.01)
session_id = panel.session.session_id
turn_id = panel._steering_turn_id
panel.set_input_text('提交之后 GUI 还没消费')
panel.send_message(steer=True)   # 忙时插话（W9-UX §4：显式入口）
for _ in range(100):
    app.processEvents(); time.sleep(0.005)
    if panel._steering_pending:
        break
message_id = next(iter(panel._steering_pending))
open(meta, 'w', encoding='utf-8').write(json.dumps({
    'session_id': session_id, 'turn_id': turn_id, 'message_id': message_id,
}))
gate.set()
# 这里必须阻塞 GUI 线程等 worker 的提交事件；若 processEvents 轮询，GUI 会先消费
# committed 信号，测到的就不再是“已提交但 GUI 未消费”的崩溃窗口。
assert committed.wait(15), 'worker 未在预算内抵达真实提交接缝'
# 从主线程真崩，比在工作线程里终止稳定（Windows/Qt 下后者偶发原生崩溃）。
_die(7)
"""


_DELIVERY_CRASH = _HEAD + """
class GoodProvider(OpenAICompatibleProvider):
    def _complete_json(self, payload, config, response_holder, on_submit=None):
        return {'content':'', 'tool_calls':[]}
    def _stream_answer(self, messages, config, cancel_event, response_holder, on_submit=None):
        yield '生成完成但 GUI 还没落盘的回答'
        return True

class CrashOnFinished(asst_panel.AssistantPanel):
    def _on_finished(self, request_id, text):
        # 真实 GUI 交付窗口：provider 的 generation_terminal 已经写了，
        # 回复尚未落盘、delivery 尚未确认。
        _die(9)

service = ChatService(provider=GoodProvider())
panel = CrashOnFinished(cfg, service=service)
panel.set_input_text('这一轮要在交付前崩')
panel.send_message()
session_id = panel.session.session_id
turn_id = panel._steering_turn_id
open(meta, 'w', encoding='utf-8').write(json.dumps({
    'session_id': session_id, 'turn_id': turn_id,
}))
deadline = time.time() + 20
while time.time() < deadline:
    app.processEvents(); time.sleep(0.01)
_die(10)
"""


def test_offer_crash_through_real_panel_keeps_text_and_attachment(tmp_path):
    completed = _run_child(tmp_path, _OFFER_CRASH)
    assert completed.returncode == 7, completed.stderr[-800:]
    meta = json.loads((tmp_path / "crash-meta.json").read_text(encoding="utf-8"))
    cfg = Config(base=tmp_path / "cfg")
    store = journal_mod.SupplementStore(cfg, meta["session_id"])
    items = store.items(meta["turn_id"])
    assert [item["state"] for item in items] == ["pending"]
    assert items[0]["message_id"] == meta["message_id"]
    assert items[0]["display_text"].startswith("崩溃前打的那句补充")
    assert "attachment-note.txt" in items[0]["display_text"]
    assert items[0]["attachments"][0]["path"] == meta["attachment"]
    folded = journal_mod.load_turn(cfg, meta["session_id"], meta["turn_id"])
    assert folded is not None and folded.needs_recovery is True
    assert meta["message_id"] in folded.steering_offered
    assert folded.steering_injected == ()


def test_commit_then_gui_unconsumed_crash_keeps_committed_text(tmp_path):
    completed = _run_child(tmp_path, _COMMIT_CRASH)
    assert completed.returncode == 7, completed.stderr[-800:]
    meta = json.loads((tmp_path / "crash-meta.json").read_text(encoding="utf-8"))
    cfg = Config(base=tmp_path / "cfg")
    store = journal_mod.SupplementStore(cfg, meta["session_id"])
    items = store.items(meta["turn_id"])
    assert [item["state"] for item in items] == ["committed"], (
        "commit 成功、GUI 未消费时，正文必须仍是 committed 可取回")
    assert items[0]["display_text"] == "提交之后 GUI 还没消费"
    folded = journal_mod.load_turn(cfg, meta["session_id"], meta["turn_id"])
    assert folded is not None
    assert folded.steering_injected == (meta["message_id"],)
    assert folded.delivery_committed is False
    assert folded.needs_recovery is True


def test_real_delivery_crash_reports_unconfirmed_not_completed(tmp_path):
    completed = _run_child(tmp_path, _DELIVERY_CRASH)
    assert completed.returncode == 9, completed.stderr[-800:]
    meta = json.loads((tmp_path / "crash-meta.json").read_text(encoding="utf-8"))
    cfg = Config(base=tmp_path / "cfg")
    folded = journal_mod.load_turn(cfg, meta["session_id"], meta["turn_id"])
    assert folded is not None
    assert folded.generation_terminal == journal_mod.OUTCOME_COMPLETED
    assert folded.delivery_committed is False
    assert folded.needs_recovery is True
    title, detail, _can = journal_mod.recovery_card_text(folded)
    assert "交付未确认" in detail
    # 会话里只有用户那句，没有助手回复；恢复必须说交付未确认。
    from pet.assistant import session as session_view

    session = session_view.store(cfg).load(
        meta["session_id"], session_view.character_id())
    assert session is not None
    assert [message.role for message in session.messages] == ["user"]
