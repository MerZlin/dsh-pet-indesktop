# -*- coding: utf-8 -*-
"""D4.5-A8：`verification_inconclusive` 在产品面的终态文案与 `pendingItems`。

Harness 侧（`crates/pet-harness/tests/verification_inconclusive.rs`）已经证明：没有
判据、判据跑不起来、验证器自己超时/自挂，都不再落 `verification_failed`，而是
`failed·verification_inconclusive` + 部分交付 + `pendingItems`。本文件钉的是**产品面
那半段**——同一个终态到了面板、任务中心、桌面通知和 headless 上，不许被说成
「完成」，也不许被说成「这一轮没做成」。

两条不同的话必须一直是两句：

* 「这一轮没做成」= 有独立判据，判过，没过（`verification_failed`）；
* 「已交付/已回复 · 未独立核验」= 没有任何判据判定过（`verification_inconclusive`）。

2026-11-15 W9-UX（Astra 裁决 6「交付状态与验证徽标分开」）改了口径：这一档不再写
「无法判定是否做成」（读起来像失败，而且把一句判据缺失的话放进了主状态位），改成
**主状态说交付、徽标说没独立核验**。本文件的三条纪律不变，断言跟着变严：除措辞之外
还要钉住 `summary_kind != "failed"` 与 `delivery_status`/`verification_status` 两个机器字段。
本文件的用例是**改口径**而非放宽：新增的两条断言（配色档、交付/核验两字段）在旧实现
下同样会红。

四值终态仍是 `failed`（契约四态封闭，没有第五个"部分完成"态），所以本文件同时钉住
"四值没变"与"措辞变了"这两件事：`outcome` 照旧是 `failed`，用户读到的那一句不是失败。

**2026-11-17 W30-N07 之后补注**：契约不再是四态——第五终态 `delivered_unverified`
（唯一码 `delivered_without_criteria`）专收"**提交时没声明判据**、答复正常生成并交付"
的那一路。所以 `verification_inconclusive`（四值 `failed`）现在只剩"**有判据**但验证器
不可用/超时/给不出 verdict"这一族；下面两条真机用例原先用 `verify=off` 制造"没有判据"，
今天那一路产出的是第五态，断言随之改成第五态的中性口径（改口径而非放宽：新增了
`terminal_state`/`verification_status`/job 状态三条机器判据）。

**2026-11-30 补注**：job 那一格也不再记成 `STATUS_FAILED`——它借第五态的中性终止状态
（`delivered_unverified`）。理由是任务卡片的徽标与任务通知会把 `failed` 直接渲染成
「失败」，而同一份投影的状态行写的是「已交付 · 未独立核验」：同一屏上自相矛盾，且
用户在自己的工作从没被任何判据检查过一次时读到的是"你失败了"。`terminal_state` 字段
仍是 `failed`，一个字的原始事实都没改写。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from pet.assistant import harness_projection as proj
from pet.assistant import jobs as jobs_mod
from pet.assistant import notify as notify_mod
from pet.assistant import terminal_report as report_mod
from pet.chat import terminal_reason as reason

PENDING = ("no independent criterion judged this turn: pass `verification` in the "
           "submission (a command that checks the result, run as a separate process) so "
           "that completion is decided by evidence")

INCONCLUSIVE_STATE = "已交付 · 结果待确认"
#: W30-N07 第五态那一句（`verify=off` 的真机回合今天收口到这里）。
DELIVERED_UNVERIFIED_STATE = report_mod.DELIVERED_UNVERIFIED_STATE


def _durable(category, payload, sequence, **identity_over):
    from tests.test_harness_projection import durable

    return durable(category, payload, sequence, **identity_over)


def _inconclusive_projection():
    """一份真实的 `turn_terminal` + `delivery` 事件流 → 投影。

    形状逐字段抄自 Rust 侧真实样本（`verification_inconclusive.rs` 的真实进程用例）：
    终态 `failed`、一个 `verification_inconclusive` 码（带 detail）、`pendingItems`
    非空、`partialResultsRef` 非空；交付是 `partial: true` 且 `verificationId` 缺失。
    """
    p = proj.HarnessProjection()
    p.apply(_durable("delivery", {
        "deliveryId": "delivery:t1",
        "contentRef": {"blobId": "blob:sha256:" + "a" * 64,
                       "digest": "sha256:" + "a" * 64,
                       "durability": "fsynced", "reachable": True, "totalBytes": 12},
        "contentDigest": "sha256:" + "b" * 64,
        "partial": True,
        "pendingItems": [PENDING],
    }, 1))
    p.apply(_durable("turn_terminal", {
        "turnId": "turn:t1",
        "terminalState": "failed",
        "reasonCodes": [{
            "code": "verification_inconclusive",
            "detail": "no verification spec was supplied, so nothing judged this turn's "
                      "work and completion cannot be claimed; pass `verification` in the "
                      "submission payload",
        }],
        "verificationId": None,
        "partialResultsRef": {"blobId": "blob:sha256:" + "c" * 64,
                             "digest": "sha256:" + "c" * 64,
                             "durability": "fsynced", "reachable": True, "totalBytes": 40},
        "pendingItems": [PENDING],
        "budgetSnapshotRef": None,
        "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                       "executionQuiescent": True, "sideEffectUnknown": False},
        "finalizationAttempts": 0,
    }, 2))
    return p.snapshot()


def test_the_inconclusive_terminal_is_not_worded_as_a_failure():
    """状态行那句话必须是"无法判定"，并且与"没做成"那句**不是同一句**。"""
    view = _inconclusive_projection()
    assert view.reason_codes == (reason.REASON_VERIFICATION_INCONCLUSIVE,)
    assert view.summary == INCONCLUSIVE_STATE
    failed_text = report_mod.state_text_for(reason.REASON_FAILED)
    assert view.summary != failed_text, (
        "「没人判过」与「判过没通过」共用一句话就是假失败："
        f"{view.summary!r} vs {failed_text!r}")
    assert "没做成" not in view.summary
    # W9-UX：配色档与两个机器字段（裁决 6 的交付/核验分离）。旧实现里这一档 kind=failed、
    # 两个字段都不存在——所以这三条在改之前同样是红的。
    assert view.summary_kind == "inconclusive", view.summary_kind
    assert view.delivery_status == "delivered", view.delivery_status
    assert view.verification_status == "unverified", view.verification_status


def test_the_inconclusive_terminal_stays_failed_and_names_what_is_missing():
    """四值不许变成功、job 分类不许是失败、待办要原样带出。

    2026-11-30（本批）改了口径的**只有 job 那一格**：四值仍是 `failed`（契约封闭，
    `terminal_state` 字段照旧写 `failed`），但 job 的**产品状态**不再是 `STATUS_FAILED`。
    修前这里记成 `STATUS_FAILED`，于是任务卡片的徽标写「失败」、任务通知写「没做成」，
    而同一份投影的状态行写的是「已交付 · 未独立核验」——同一屏上自相矛盾，且用户在自己
    的工作从没被任何判据检查过一次时读到的是"你失败了"。现在它借第五态的中性终止状态：
    不是 `done`（伪称做成），也不是 `failed`（假失败）；原始终态一个字都没改写。
    """
    view = _inconclusive_projection()
    assert view.outcome == "failed", "没有判据就没有完成，四值仍是 failed"
    assert view.outcome != "completed"
    job = view.job_view()
    assert job["status"] == jobs_mod.STATUS_DELIVERED_UNVERIFIED
    assert job["status"] != jobs_mod.STATUS_FAILED, "「没人判过」不许被记成一次失败"
    assert job["status"] != jobs_mod.STATUS_DONE, "也不许被记成做成了"
    assert job["terminal_state"] == "failed", "原始终态是事实，一个字都不许改写"
    # 中性状态不带失败原因：`error` 那一格会被卡片当失败渲染（第五态同一条纪律）。
    assert job["error"] == "", job["error"]
    assert view.summary == INCONCLUSIVE_STATE
    assert view.pending_items == (PENDING,), view.pending_items


def test_the_desktop_notice_does_not_say_the_turn_failed():
    """窗口隐藏时的通知同样不许把"没人判"说成"没做成"。"""
    notice = notify_mod.build_notice(
        outcome="failed", code=reason.REASON_VERIFICATION_INCONCLUSIVE)
    assert "结果待确认" in notice.body, notice.body
    assert "没做成" not in notice.body
    assert "完成" not in notice.body and "做完了" not in notice.body
    assert "点一下" in notice.body
    # 真正的失败那一句还在（否则这条断言会退化成"什么都不说"）。
    failed_notice = notify_mod.build_notice(
        outcome="failed", code=reason.REASON_FAILED)
    assert "没做成" in failed_notice.body
    assert notice.body != failed_notice.body


def test_the_reason_wording_is_unique_and_reachable():
    """一个码一句：新码既要有措辞，也不许和别的码撞车。"""
    texts = {code: report_mod.state_text_for(code) for code in sorted(reason.REASONS)}
    assert texts[reason.REASON_VERIFICATION_INCONCLUSIVE] == INCONCLUSIVE_STATE
    assert list(texts.values()).count(INCONCLUSIVE_STATE) == 1, texts
    assert reason.REASON_VERIFICATION_INCONCLUSIVE in reason.TERMINATION_ORDER


# ---------------------------------------------------------------- 真面板 / 真 Harness
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
from tests.test_harness_client_support import (  # noqa: E402
    harness_binary,
    isolated,
    write_script,
)

app = QApplication.instance() or QApplication([])

HARNESS_BINARY = harness_binary()


def _pump(condition, budget: float = 120.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return condition()


@pytest.mark.skipif(HARNESS_BINARY is None,
                    reason="pet-harness is not built on this machine")
def test_the_panel_shows_the_unjudged_terminal(tmp_path):
    """真面板 + 真 `pet-harness`（stdio、脚本 provider）：没有判据的一轮。

    用户可见的结果必须同时满足三件事：状态行**整行收起**（不贴内核词汇、也不说「完成」，
    更不说「这一轮没做成」）、问题行把 Harness 终态自己点名的 `pendingItems` 摆出来、
    job 记录是**中性终止**状态（既不是 done 也不是 failed）。

    W30-N07（2026-11-17）：这一轮从"`failed · verification_inconclusive`"改由第五终态
    `delivered_unverified` 收口——断言跟着改口径，并新增三条机器判据（终态值、核验口径、
    job 状态），旧实现一条都过不去。
    """
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "panel.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "panel truth"}}],
             "finishReason": "tool_use"},
            {"text": "写完了，但这一轮没有任何判据。", "finishReason": "stop"},
        ])
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "harness-store"))
        config.set("chat_agent_write_root", str(workspace))
        # 三态里唯一会走到"没有判据"的那一档：显式 off（`verification_default` 的
        # 第二档，`None` 原样提交给 Harness）。
        config.set("assistant_harness_verify", "off")
        assert config.save() is True

        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text("写一条面板记录")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert lane is not None and lane.turn is not None, "这一轮必须在 Harness 上跑"
            assert _pump(lambda: not panel._busy), f"回合没有收口：{panel.state_text()}"

            # 这一行**整行收起**。用户原话「这是用户看的，不是给你我看的状态机」——
            # 普通一句回答不该顶一条内核词汇（「已答复，未独立核验」/「本轮没有独立核验」）；
            # 而结论为空时旧实现会回落成「完成 · N 次请求…」，那是另一种假话。
            # 用量在输入框下面那行小字里，不在这行重复。
            state = panel.state_label.text()
            assert state == "", state
            assert DELIVERED_UNVERIFIED_STATE.rstrip("。") not in state, state
            assert not state.startswith("完成"), state
            # 第五态的三条机器判据（裁决 §3 第 8/9 行）。
            assert lane.last_view.terminal_state == "delivered_unverified"
            assert lane.last_view.verification_status == "unverified"
            # 缺判据协议细节不常驻普通对话的问题行。
            assert panel.attachment_notice.text() == ""
            assert not panel.attachment_notice.isVisible()
            job = panel.job_registry().jobs(panel.current_session_id())
            statuses = [entry.status for entry in job]
            assert statuses == [jobs_mod.STATUS_DELIVERED_UNVERIFIED], statuses
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()


@pytest.mark.skipif(HARNESS_BINARY is None,
                    reason="pet-harness is not built on this machine")
def test_a_new_turn_clears_the_stale_pending_line(tmp_path):
    """那一行是"这一轮缺判据"，不是永久横幅：下一轮派发时它必须收起来。"""
    with isolated(tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir(parents=True, exist_ok=True)
        target = workspace / "panel.txt"
        script = write_script(tmp_path, [
            {"toolCalls": [{"name": "fs.write",
                            "arguments": {"path": str(target).replace("\\", "/"),
                                          "content": "panel truth"}}],
             "finishReason": "tool_use"},
            {"text": "第一轮没有判据。", "finishReason": "stop"},
        ])
        config = Config(base=tmp_path / "config-root")
        config.set("assistant_harness_engine", session_mod.ENGINE_STDIO)
        config.set("assistant_harness_script", str(script))
        config.set("assistant_harness_approval", "allow")
        config.set("assistant_harness_root", str(tmp_path / "harness-store"))
        config.set("chat_agent_write_root", str(workspace))
        config.set("assistant_harness_verify", "off")
        assert config.save() is True

        panel = asst_panel.AssistantPanel(config, service=_FakeService())
        try:
            panel.set_input_text("写一条面板记录")
            panel.send_message()
            lane = lane_mod.lane_for(panel)
            assert _pump(lambda: not panel._busy)
            assert panel.attachment_notice.text() == ""

            panel.set_input_text("再来一条")
            panel.send_message()
            assert _pump(lambda: not panel._busy, budget=120.0)
            # 第二轮同样不把核验协议细节写入常驻问题行。
            assert panel.attachment_notice.text() == ""
        finally:
            lane_mod.close_lane(panel)
            panel.deleteLater()
            _pump_deferred()
