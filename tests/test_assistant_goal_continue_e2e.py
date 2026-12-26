import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtWidgets import QLabel, QLineEdit, QPushButton

from pet.assistant import harness_lane, harness_session
from pet.assistant.cards import STATE_DONE
from pet.config import _default_agent_write_root_cached, default_agent_write_root
from tests.test_assistant_delivery_notify import _arm
from tests.test_assistant_harness_panel import _pump
from tests.test_assistant_panel import _pump_deferred
from tests.test_harness_client_support import harness_binary, isolated, write_script

pytestmark = pytest.mark.skipif(harness_binary() is None, reason="pet-harness is not built")


@contextmanager
def _isolated_goal_environment(tmp_path):
    try:
        with isolated(tmp_path):
            _default_agent_write_root_cached.cache_clear()
            yield
    finally:
        _default_agent_write_root_cached.cache_clear()


def test_goal_environment_restores_workspace_across_cache_boundaries(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    monkeypatch.setenv("USERPROFILE", str(outside))
    monkeypatch.setenv("HOME", str(outside))
    monkeypatch.delenv("OneDrive", raising=False)
    monkeypatch.delenv("OneDriveCommercial", raising=False)
    _default_agent_write_root_cached.cache_clear()
    try:
        assert Path(default_agent_write_root()) == outside / "Desktop"
        with _isolated_goal_environment(tmp_path):
            assert Path.home() == tmp_path / "profile"
            assert Path(default_agent_write_root()) == Path.home() / "Desktop"
        assert Path.home() == outside
        assert Path(default_agent_write_root()) == outside / "Desktop"
    finally:
        _default_agent_write_root_cached.cache_clear()


def _advance_durable_after_old_snapshot(monkeypatch, previous, client):
    arrived = Event()
    original = harness_session.HarnessTurn.view

    def terminal(event):
        if (getattr(event, "category", "") == "turn_terminal"
                and event.identity.session_id == previous.session_id
                and event.identity.turn_id != previous.turn_id):
            arrived.set()

    unsubscribe = client.subscribe(terminal)
    captured = False

    def view(turn):
        nonlocal captured
        if not captured and turn.harness_turn_id and turn.harness_turn_id != previous.turn_id:
            captured = True
            assert arrived.wait(15), "the reader did not apply the real continuation terminal"
            return previous
        return original(turn)

    monkeypatch.setattr(harness_session.HarnessTurn, "view", view)
    return unsubscribe, lambda: captured


@pytest.mark.parametrize(("kind", "interleave", "destination"), [
    pytest.param("manual", False, "same", id="manual-active"),
    pytest.param("manual", False, "empty", id="manual-cross-empty"),
    pytest.param("manual", False, "unrelated", id="manual-cross-unrelated"),
    pytest.param("check", False, "same", id="check-no-basis"),
    pytest.param("check", False, "unrelated", id="check-cross-no-basis"),
    pytest.param("check", True, "same", id="check-terminal-interleave"),
])
def test_continue_delivers_in_the_open_conversation(tmp_path, monkeypatch, kind, interleave, destination):
    first_text = "上一轮结论：已检查目录。"
    reply_text = "本轮续作：已复核差异。"
    objective = "复核工作区的差异清单"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = tmp_path / "harness-store"
    with _isolated_goal_environment(tmp_path):
        prompt = "请分几轮检查目录，最后由我核对清单。"
        criterion = {"id": f"{kind}:review", "statement": "独立核对目录", "required": True,
                     "kind": kind, "evidence": {},
                     "independence": "user_attested" if kind == "manual" else "machine"}
        creation = [{"toolCalls": [{"name": "goal.create", "arguments": {
            "objective": objective, "basis": prompt, "criteria": [criterion],
        }}], "finishReason": "tool_use"}] if kind == "manual" else []
        unrelated = "与目标无关：松鼠住在树上。"
        script = write_script(tmp_path, [*creation,
            {"text": first_text, "finishReason": "stop"},
            *([{"text": unrelated, "finishReason": "stop"}] if destination == "unrelated" else []),
            {"text": reply_text, "finishReason": "stop"},
            *([{"text": "已读到上一轮续作。", "finishReason": "stop"}]
              if kind == "manual" and destination == "unrelated" else []),
        ])
        panel, _, config, _ = _arm(tmp_path / "config-root")
        config.set("assistant_harness_engine", harness_session.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        # 身份只从生产装配的接缝给（脚本路径自己会追加一次），不要再塞进 extra_args。
        monkeypatch.setattr(
            harness_session,
            "workspace_identity_args",
            lambda config, workspace=None, root=None: (
                "--workspace-id", "workspace:goal-e2e"),
        )
        config.set("assistant_harness_root", str(root))
        config.set("assistant_harness_verify", "off")
        config.set("assistant_goal_autocontinue", False)
        config.set("chat_agent_write_root", str(workspace))
        assert config.save()
        lane = harness_lane.lane_for(panel)
        card = panel.goal_conversation_card

        def events():
            with closing(sqlite3.connect(root / "harness.sqlite3")) as db:
                return db.execute("SELECT row_id, session_id, turn_id, category, envelope "
                                  "FROM events ORDER BY row_id").fetchall()

        def button(text):
            buttons = [b for b in card.findChildren(QPushButton) if b.isVisible()]
            match = next((b for b in buttons if b.text() == text), None)
            assert match is not None, f"没有「{text}」按钮：{[b.text() for b in buttons]}"
            return match

        unsubscribe = None
        try:
            panel.show()
            panel.set_input_text(prompt)
            panel.send_message()
            if kind == "manual":
                assert _pump(lambda: lane._approval_card is not None, 15)
                lane._approval_card.allow_button.click()
            assert _pump(lambda: lane.turn is None and lane.last_view and lane.last_view.is_terminal, 30)
            origin = lane.last_view.session_id
            client = lane.assistant().client()
            evidence = {} if kind == "manual" else {
                "command": [sys.executable, "-c", "from pathlib import Path; "
                            "assert Path('independent-input').read_text() == 'present'"],
                "cwd": ".", "timeoutMs": 10000, "maxOutputBytes": 4096, "expectedExit": 0,
            }
            (workspace / "independent-input").write_text("present", encoding="utf-8")
            if kind == "manual":
                goals = client.call("goal.list", {})["goals"]
                assert len(goals) == 1
                goal = goals[0]
                assert goal["goalId"].startswith("goal:model-")
            else:
                goal = client.call("goal.create", {
                    "objective": objective, "confirmedBy": "user_clicked_continue_until_done",
                    "mutationId": "test-create", "acceptance": {"mode": "all", "criteria": [
                        {**criterion, "evidence": evidence},
                    ]},
                })
            if destination != "same":
                panel.new_session()
                if destination == "unrelated":
                    panel.set_input_text("松鼠住在哪里？")
                    panel.send_message()
                    assert _pump(lambda: lane.turn is None and lane.last_view
                                 and lane.last_view.body == unrelated, 30)
            target_session = lane.harness_session_id()
            assert (target_session == origin) == (destination == "same")
            previous_row = events()[-1][0]
            if kind != "manual" or destination != "same":
                paused = client.call("goal.pause", {"goalId": goal["goalId"], "mutationId": "test-pause",
                                                   "expectedRevision": goal["storedRevision"]})
                assert paused["status"] == "paused"
            expected_status = "active" if kind == "manual" and destination == "same" else "paused"
            card.refresh()
            assert _pump(lambda: card.isVisible() and card.isEnabled() and card._cards
                         and card._cards[0].status == expected_status)
            if expected_status == "active":
                visible = [label.text() for label in card.findChildren(QLabel) if label.isVisible()]
                assert not any("正在推进" in text for text in visible), visible
                assert any("未在运行" in text for text in visible), visible
            if interleave:
                unsubscribe, captured = _advance_durable_after_old_snapshot(
                    monkeypatch, lane.last_view, client)
            captured_submissions = []
            original_submit = harness_session.HarnessTurn.submit

            def capture_submit(turn):
                receipt = original_submit(turn)
                captured_submissions.append(turn.submission)
                return receipt

            monkeypatch.setattr(harness_session.HarnessTurn, "submit", capture_submit)
            button("展开判据").click()
            button("继续").click()
            submitted = lane.turn
            submission, = captured_submissions
            assert submission.identity.session_id == target_session
            assert submission.payload["goalContinuation"]["goalId"] == goal["goalId"]
            if expected_status == "active":
                card._render(None, "")
                visible = [label.text() for label in card.findChildren(QLabel) if label.isVisible()]
                assert any("正在执行" in text for text in visible), visible
                assert not any("未在运行" in text for text in visible), visible
            if interleave:
                assert captured(), "the publication boundary was not exercised"
            assert _pump(lambda: any(row[0] > previous_row and row[3] == "turn_terminal"
                                     for row in events()))
            fresh = [r for r in events() if r[0] > previous_row]
            delivery = [r for r in fresh if r[3] in {"model_message", "turn_terminal"}]
            current = [r for r in delivery if r[1] == target_session]
            assert {r[3] for r in current} == {"model_message", "turn_terminal"}, (
                f"当前会话 {target_session} 缺续作事件；实际投递 {[(r[0], *r[1:4]) for r in delivery]}"
            )
            assert len({r[2] for r in current}) == 1
            assert not any(r[1].startswith("session:goal-window-") for r in fresh)
            intent = next(json.loads(r[-1])["payload"] for r in fresh if r[3] == "user_intent")
            content = client.read_blob_text(intent["contentRef"]["digest"])
            assert objective in content and "独立核对目录" in content
            assert unrelated not in content, "串入了当前会话与目标无关的答复"
            if kind == "manual":
                assert first_text in content
            else:
                assert first_text not in content
                assert "没有取到上一轮" in content
            terminal = json.loads(current[-1][-1])["payload"]
            assert terminal["terminalState"] == ("delivered_unverified" if kind == "manual" else "completed")
            assert _pump(lambda: lane.last_view and lane.last_view.turn_id == current[-1][2]
                         and lane.last_view.is_terminal and not panel._busy, 30), (
                f"state={panel.state_text()!r} busy={panel._busy} sid={lane.harness_session_id()} "
                f"last={getattr(lane.last_view, 'turn_id', '')} "
                f"receipt={submitted.harness_turn_id if submitted else None} "
                f"projection={submitted.view().turn_id if submitted else None} "
                f"projection_terminal={submitted.view().terminal_state if submitted else None} "
                f"consumer_error={submitted.error if submitted else None!r} "
                f"fault={lane.fault!r} expected={current[-1][2]}")
            assert lane.last_view.body == reply_text
            answer = panel._answer_bubble()
            assert answer.isVisible() and answer.text() == reply_text and answer.state() == STATE_DONE

            def visible_progress():
                return next((label.text() for label in card.findChildren(QLabel)
                             if label.isVisible() and "续作 1/" in label.text()
                             and "请求 1/" in label.text()), "")

            assert _pump(visible_progress)
            readback = client.call("goal.read", {"goalId": goal["goalId"]})
            assert readback["consumedTurns"] == 1 and readback["deliveredWindows"] == []
            proofs = [r for r in fresh if r[3] == "verification_evidence"]
            if kind == "manual":
                assert not proofs and terminal["verificationId"] is None
                assert "已答复" in lane.last_view.summary and "核验" not in lane.last_view.summary
                assert not readback["evidence"][0]["passed"]
            else:
                assert proofs and readback["evidence"][0]["passed"] is True
                assert json.loads(proofs[0][-1])["payload"]["verifierIndependence"] == "separate_process"
            if kind == "manual" and destination == "unrelated":
                panel.new_session()
                # 新语义（2026-12-08）：开放目标不每一轮都停下来等人——这一轮收口、判据还没
                # 满足时目标仍是 active（只有等你回答/被阻塞才是别的状态）。没有签认就绝不许
                # completed，证据也必须还是 passed=false、没有任何 user_attested 的通过记录。
                assert _pump(lambda: card.isEnabled() and card._cards
                             and card._cards[0].status == "active"), (
                    [(g.status, g.status_text) for g in card._cards], card._notice.text())
                record = client.call("goal.read", {"goalId": goal["goalId"]})
                assert record["status"] == "active", record
                assert record["status"] != "completed", record
                assert record["uncovered"], record
                assert "manual:review" in record["uncovered"], record
                assert record["evidence"] and record["evidence"][0]["passed"] is False, record
                assert not any(row.get("independence") == "user_attested" and row.get("passed")
                               for row in record["evidence"]), record
                visible = [label.text() for label in card.findChildren(QLabel) if label.isVisible()]
                assert not any("目标已完成" in text for text in visible), visible
                assert not any("你已核对" in text for text in visible), visible
                if not any(b.isVisible() and b.text() == "继续" for b in card.findChildren(QPushButton)):
                    button("展开判据").click()
                previous_row = events()[-1][0]
                button("继续").click()
                assert _pump(lambda: lane.turn is None and lane.last_view.body == "已读到上一轮续作。", 30)
                latest_intent = next(json.loads(row[-1])["payload"] for row in events()
                                     if row[0] > previous_row and row[3] == "user_intent")
                latest = client.read_blob_text(latest_intent["contentRef"]["digest"])
                assert reply_text in latest and first_text not in latest and unrelated not in latest
            for row_id, session, turn, category, envelope in current:
                payload = json.loads(envelope)["payload"]
                value = ([(block.get("text")) for block in payload["blocks"]] if category == "model_message"
                         else (payload["terminalState"], payload["reasonCodes"][0]["code"]))
                print(row_id, session, turn, category, value)
            print(visible_progress())
        finally:
            if unsubscribe is not None:
                unsubscribe()
            harness_lane.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()


def test_goal_gestures_remain_in_conversation_after_reopen(tmp_path, monkeypatch):
    from pet.assistant.panel import AssistantPanel
    from pet.config import Config

    objective = "复核差异清单"
    basis = "请记下目标"
    statement = "由我亲自核对并确认差异清单"
    note = "我对照了 catalog.txt 和 reference.txt：B 分别为 birch 和 beech；A、C 一致。"
    # 手势按产品契约里**真实可执行**的顺序走：暂停 → 继续 → 签认。2026-12-08 起，签认把
    # 唯一一条 required 判据（manual，由你本人核对）记为已满足，引擎据此把目标记为完成；
    # completed 不再提供暂停/继续，所以那两条必须在它还能执行时发生——不伪造完成、也不
    # 删历史检查，完成之后另有一条"引擎真的拒绝"的契约断言。
    # 手势行写的是目标记录里的 `objective`：引擎 2026-12-11 起它恒等于用户原话
    # （`basis`），模型自己拟的那句只进 `objectiveLabel`（卡片副标题「模型归纳」）。
    expected = [
        f"你的操作 · 你暂停了目标：「{basis}」",
        f"你的操作 · 你继续了目标：「{basis}」",
        f"你的操作 · 你已核对（非机器验证）：「{statement}」；核对说明：「{note}」",
    ]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "catalog.txt").write_text("A elm\nB birch\nC ash\n", encoding="utf-8")
    (workspace / "reference.txt").write_text("A elm\nB beech\nC ash\n", encoding="utf-8")
    config_root = tmp_path / "config-root"
    with _isolated_goal_environment(tmp_path):
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "goal.create", "arguments": {
                "objective": objective, "basis": basis,
                "criteria": [{"id": "manual-confirmation", "kind": "manual",
                              "statement": statement, "required": True,
                              "independence": "user_attested", "evidence": {}}],
            }}], "finishReason": "tool_use"},
            {"text": "已记下清单。", "finishReason": "stop"},
            # 续作那一轮由模型**提出完成**（DONE 只是提议）：引擎只允许在提案之后签认，
            # 而签认本身仍是"你本人的话"，不是机器验证。
            {"text": "DONE 清单已核对完，等你本人确认。", "finishReason": "stop"},
        ])
        panel, _, config, _ = _arm(config_root)
        config.set("assistant_harness_engine", harness_session.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_root", str(tmp_path / "harness-store"))
        config.set("assistant_harness_verify", "off")
        config.set("assistant_goal_autocontinue", False)
        config.set("chat_agent_write_root", str(workspace))
        # 身份只从生产装配的接缝给（脚本路径自己会追加一次），不要再塞进 extra_args。
        monkeypatch.setattr(
            harness_session,
            "workspace_identity_args",
            lambda config, workspace=None, root=None: (
                "--workspace-id", "workspace:goal-receipts"),
        )
        assert config.save()
        lane = harness_lane.lane_for(panel)
        card = panel.goal_conversation_card

        def click(text):
            button = next(b for b in card.findChildren(QPushButton)
                          if b.isVisible() and b.text() == text)
            button.click()

        def ready(status):
            return card.isVisible() and card.isEnabled() and any(
                goal.status == status for goal in card._cards)

        def assert_history(view, phase):
            from pet.assistant.cards import StepBar

            layout = view.conversation_layout
            rows = [item.widget() for i in range(layout.count())
                    if (item := layout.itemAt(i)) and isinstance(item.widget(), StepBar)]
            assert all(row.isVisible() and not row.tool_cards() and row.tool_call_count() == 0
                       for row in rows)
            lines = [line for row in rows for line in row.lines()]
            print(f"{phase} {lines}")
            assert lines == expected
            assert [row.findChild(QLabel, "assistant-step-text").text() for row in rows] == expected
            visible = [label.text() for label in view.findChildren(QLabel) if label.isVisible()]
            visible.extend(bubble.text() for bubble in view._bubbles)
            assert not any(word in line for line in visible for word in
                           ("验证通过", "已确认无误", "模型拟定的目标："))
            assert all(b.text() == "请记下目标" for b in view._bubbles if b.role == "user")
            assert all(row.findChild(QLabel, "assistant-step-text").wordWrap() for row in rows)

        try:
            panel.show()
            panel.set_input_text("请记下目标")
            panel.send_message()
            assert _pump(lambda: lane._approval_card is not None, 15)
            lane._approval_card.allow_button.click()
            assert _pump(lambda: lane.turn is None and lane.last_view and lane.last_view.is_terminal, 30)
            origin, old_turn = lane.last_view.session_id, lane.last_view.turn_id
            assert _pump(lambda: ready("active"))
            click("展开判据")

            def labels():
                return [label.text() for label in card.findChildren(QLabel) if label.isVisible()]

            def disclosure():
                return next((b for b in card.findChildren(QPushButton)
                             if b.isVisible() and b.text() in {"展开判据", "收起判据"}), None)

            def show_criteria():
                button_ = disclosure()
                if button_ is not None and button_.text() == "展开判据":
                    button_.click()

            # 1) 暂停：active 上合法
            click("暂停")
            assert _pump(lambda: ready("paused")), (
                card._notice.text(), [g.status for g in card._cards])
            # 2) 继续：paused 上合法，提交一轮**真实**的续作（不是伪造完成）
            click("继续")
            assert _pump(lambda: lane.turn is None and lane.last_view and
                         lane.last_view.turn_id != old_turn and lane.last_view.is_terminal, 30)
            # 模型提出了完成（DONE 只是提案）、人工那一档还没签认 → 引擎停在等你签认；
            # 这不是"每轮都停下来等人"（那一条由 test_continue_delivers… 钉住），
            # 而是"有一份提案等你本人核对"。
            assert _pump(lambda: ready("waiting_user")), (
                card._notice.text(), [g.status for g in card._cards])
            assert _pump(lambda: not card._loading), "目标卡被动重读未收口"
            # 3) 签认：说明为空先被本地挡住（按钮禁用；即使被程序化派发也零发送、不留痕）
            show_criteria()
            sign = next(b for b in card.findChildren(QPushButton)
                        if b.isVisible() and b.text() == "签认")
            assert not sign.isEnabled(), "空说明应在本地禁用签认按钮"
            sign.click()
            waiting_goal = next(g for g in card._cards if g.status == "waiting_user")
            waiting_criterion = next(row.criterion_id for row in waiting_goal.criteria
                                     if row.waiting_for_user)
            card._dispatch("attest", waiting_goal.goal_id, waiting_criterion, "")
            assert _pump(lambda: "说明" in card._notice.text()), card._notice.text()
            # 被拒的那一次（说明为空）不许留下"你已核对"的收据；暂停/继续那两条是真的，留着。
            assert not any(label.isVisible() and label.text().startswith("你的操作 · 你已核对")
                           for label in panel.conversation_body.findChildren(QLabel))
            editor = card.findChild(QLineEdit)
            assert editor is not None, "判据区没有核对说明输入框"
            editor.setText(note)
            click("签认")
            # 唯一一条 required 判据由你本人核对 → 引擎按判据表记为 completed
            assert _pump(lambda: ready("completed")), (
                card._notice.text(), [g.status for g in card._cards])
            goal_id = card._cards[0].goal_id
            record = lane.assistant().client().call("goal.read", {"goalId": goal_id})
            assert record["status"] == "completed" and record["decision"] == "complete", record
            assert record["uncovered"] == [], record
            proof = next(row for row in record["evidence"]
                         if row.get("criterionId") == "manual-confirmation")
            assert proof["passed"] is True
            assert proof["independence"] == "user_attested", proof
            assert str(proof["evidenceRef"]).startswith("sha256:"), proof
            # 引擎自己那句话：这是人的签认，不是机器核验
            next_action = str(record.get("nextAction") or "")
            assert "user_attested" in next_action and "not machine-verified" in next_action, next_action
            # 卡片也这么说：完成来自你本人的核对，而不是机器验证
            assert any(text.startswith("目标已完成：") for text in labels()), labels()
            assert any("不是机器验证" in text for text in labels()), labels()
            show_criteria()
            assert any(text.startswith("[manual]") and "你已核对（非机器验证）" in text
                       for text in labels()), labels()
            assert any(text.startswith("核对凭据：") for text in labels()), labels()
            assert not any(word in text for text in labels()
                           for word in ("验证通过", "已确认无误")), labels()
            # completed 不再提供暂停/继续；引擎也真的拒绝——两边一致，没有伪造
            assert not any(b.isVisible() and b.text() in {"继续", "暂停"}
                           for b in card.findChildren(QPushButton)), (
                [b.text() for b in card.findChildren(QPushButton) if b.isVisible()])
            for method in ("goal.pause", "goal.resume"):
                refused = lane.assistant().client().call(
                    method, {"goalId": goal_id, "mutationId": f"finished-{method}",
                             "expectedRevision": record["storedRevision"]})
                assert refused.get("accepted") is False, (method, refused)
            assert_history(panel, "live")
            panel.new_session()
            # 换到一条新对话：收据只属于写它的那条会话，这里一条都不许露出来。
            assert not any(label.isVisible() and label.text().startswith("你的操作 · ")
                           for label in panel.conversation_body.findChildren(QLabel))
        finally:
            harness_lane.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()

        reopened = AssistantPanel(Config(base=config_root))
        try:
            reopened.show()
            assert reopened.select_session(origin)
            assert_history(reopened, "reload")
        finally:
            harness_lane.close_lane(reopened)
            reopened.deleteLater()
            _pump_deferred()
