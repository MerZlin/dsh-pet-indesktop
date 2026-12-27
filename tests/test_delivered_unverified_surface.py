# -*- coding: utf-8 -*-
"""W30-N07 裁决（2026-11-17）步骤 7 / 8 / 9：第五终态在产品面的落点。

裁决原文：`D:/dsh-pet-4.5/evidence/45/H0-W30-N07-DELIVERED-UNVERIFIED-RULING-2026-11-17.md`。
Harness 侧（步骤 1–6）已经能产出第五终态 `delivered_unverified`（唯一原因码
`delivered_without_criteria`、退出码 5）。本文件钉的是**用户真的能看见的那半段**：

1. **投影中性**（步骤 8）：`verification_status == "unverified"`、
   `progress_state == "ended"`、既不是 `failed` 也不是 `completed`，一句
   「已答复，未独立核验。」+ 详情「本轮未设置独立判据」；原始 terminal 与 reasonCodes
   仍读得到；正文仍来自 durable 交付；不给失败重试提示；不出现任何验证阶段词。
2. **job 与卡片**（步骤 9）：job 有**自己的中性终止状态**（不是 `done`、不是
   `failed`），卡片文案与状态行同源，侧车存取往返之后仍是第五态。
3. **产品默认判据**（步骤 7）：缺省 / 空白 / off 一律**不声明 VerifySpec**；合法显式
   命令原样保留；**畸形命令必须可见拒绝**（不是退回 `None` 让新态吞掉一个配置错误）。
4. **反向**：显式 artifacts 且零产物的回合**仍是 failed**，不许被中性化。

`_TEXTS` 里只多了**这一档自己的一行**（`turn_delivered_without_criteria`），与第四态
`turn_verification_inconclusive` 那一行刻意不同——两档共用一句就是把"没有判据"说成
"判据判不出来"（2026-12-10 修）；产品四值里也没有为它新造一档（`outcome` 是 ``""``，
理由见 `harness_projection.OUTCOME_BY_TERMINAL` 的注释）。
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_projection as proj  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import jobs_ui as jobs_ui_mod  # noqa: E402
from pet.assistant import notify as notify_mod  # noqa: E402
from pet.assistant import terminal_report as report_mod  # noqa: E402
from pet.chat import terminal_reason as reason  # noqa: E402
from pet.config import Config  # noqa: E402

from tests.test_harness_projection import durable, text_message  # noqa: E402

#: 设置抽屉与状态行都是真控件（`_refresh_capability_inventory` / `StateAction.sync`）。
app = QApplication.instance() or QApplication([])

#: 第五态那一句（裁决 §0 的「一句话裁决」，逐字）。
DELIVERED_STATE = "已答复。"
#: 详情必须点明缺的是什么。
DELIVERED_DETAIL_KEY = "没有另外执行检查"

#: 这一轮真的交付出去的正文（durable 交付里的那一份）。
ANSWER_TEXT = "四份材料已经按你给的顺序整理好，放在 work 目录下。"

#: Harness 侧真实原因码（`turn-lifecycle.md` §2.2 第五态唯一允许值）。
CRITERION_CODE = "delivered_without_criteria"
CRITERION_DETAIL = (
    "the submission carried no verification spec, so nothing judged this turn's work; "
    "the answer was delivered and is unverified")

#: 终态自己点名的待补项（第五态不要求，但真实记录里会出现，界面要说同一句话）。
PENDING = (
    "no independent criterion judged this turn: declare one verification command so that "
    "completion is decided by evidence")


# ---------------------------------------------------------------- 事件样本
def _delivery_event(sequence: int) -> dict:
    return durable("delivery", {
        "deliveryId": "delivery:t1",
        "contentRef": {"blobId": "blob:sha256:" + "a" * 64,
                       "digest": "sha256:" + "a" * 64,
                       "durability": "fsynced", "reachable": True, "totalBytes": 64},
        "contentDigest": "sha256:" + "b" * 64,
        # 裁决 §2：第五态沿用「未获验证完成资格」的 `partial: true` 表示，
        # 而产品**不许**据此把它显示成"部分答复"。
        "partial": True,
        "pendingItems": [PENDING],
    }, sequence)


def _terminal_event(sequence: int, *, state: str, codes, payload_extra=None) -> dict:
    payload = {
        "turnId": "turn:t1",
        "terminalState": state,
        "reasonCodes": codes,
        "verificationId": None,
        "partialResultsRef": {"blobId": "blob:sha256:" + "c" * 64,
                              "digest": "sha256:" + "c" * 64,
                              "durability": "fsynced", "reachable": True,
                              "totalBytes": 64},
        "pendingItems": [],
        "budgetSnapshotRef": None,
        "quiescence": {"cancelRequested": False, "logicalResultSettled": True,
                       "executionQuiescent": True, "sideEffectUnknown": False},
        "finalizationAttempts": 0,
    }
    payload.update(payload_extra or {})
    return durable("turn_terminal", payload, sequence)


def _fifth_terminal_view():
    """一条真实的第五态事件流（`model_message` + `delivery` + `turn_terminal`）→ 投影。

    字段集照契约（`turn-lifecycle.md` §2.1 第五出口 `delivery_without_verification`）：
    终态 `delivered_unverified`、唯一原因码带 detail、`verificationId` 显式为 null、
    交付是 `partial:true` 的未验证交付。这三条缺一条都不是第五态。
    """
    projection = proj.HarnessProjection()
    projection.apply(text_message(1, ANSWER_TEXT))
    projection.apply(_delivery_event(2))
    projection.apply(_terminal_event(
        3, state="delivered_unverified",
        codes=[{"code": CRITERION_CODE, "detail": CRITERION_DETAIL}],
        payload_extra={"pendingItems": [PENDING]}))
    return projection.snapshot()


def _failed_artifacts_view():
    """显式 artifacts 判据 + **零产物**的一轮（仍是 failed，W30-N07 §5 不许中性化）。"""
    projection = proj.HarnessProjection()
    projection.apply(text_message(1, "我什么都没写。"))
    projection.apply(_terminal_event(
        2, state="failed",
        codes=[{"code": "verification_failed",
                "detail": "no artifacts were written, so the artifacts criterion failed"}],
        payload_extra={"verificationId": "verification:v1",
                       "partialResultsRef": None}))
    return projection.snapshot()


# ---------------------------------------------------------------- 1. 投影中性（步骤 8）
def test_the_fifth_terminal_projects_as_neutral_delivery():
    """中性：`unverified` + `ended`，既不落 failed 也不落 completed。"""
    view = _fifth_terminal_view()
    assert view.terminal_state == "delivered_unverified"
    assert view.is_terminal is True
    assert view.progress_state == proj.PROGRESS_ENDED
    assert view.verification_status == proj.VERIFICATION_UNVERIFIED
    # 终态与四值都不许是这两档（裁决 §2 / §5 的第一条）。
    for forbidden in (proj.TERMINAL_FAILED, proj.TERMINAL_COMPLETED):
        assert view.terminal_state != forbidden
        assert view.outcome != forbidden
    assert view.outcome == "", "产品四值里没有诚实的一档：不许落 failed 也不许落 completed"
    # N07 主控裁定：第五态有自己的档名，不与 `inconclusive` 共用——共用会让第四态
    # （一次真失败）的「再跑一次」被一起收掉。
    assert view.summary_kind == report_mod.DELIVERED_UNVERIFIED_KIND, view.summary_kind
    # 交付口径：答复真的交了（durable 正文读得回来），不是"部分答复"。
    assert view.delivery_status in (proj.DELIVERY_DELIVERED, proj.DELIVERY_ANSWERED)
    assert view.delivery_status != proj.DELIVERY_PARTIAL


def test_the_fifth_terminal_has_one_sentence_and_one_detail():
    """统一文案：「已答复。」；详情说明这一轮没有另做检查（不贴内核词汇）。"""
    view = _fifth_terminal_view()
    assert view.summary == DELIVERED_STATE
    assert DELIVERED_DETAIL_KEY in view.summary_detail
    # 与「完成」「这一轮没做成」都不是同一句（共用就是假成功或假失败）。
    assert view.summary != report_mod.state_text_for(reason.REASON_NORMAL_END)
    assert view.summary != report_mod.state_text_for(reason.REASON_FAILED)
    for wrong in ("完成", "做完了", "没做成", "部分"):
        assert wrong not in view.summary, view.summary


def test_the_raw_terminal_and_reason_codes_stay_readable():
    """原文与摘要不变：原始终态与 reasonCodes 一个字段都不许被改写。"""
    view = _fifth_terminal_view()
    assert view.terminal_state == "delivered_unverified"
    assert [dict(entry)["code"] for entry in view.harness_reason_codes] == [CRITERION_CODE]
    assert dict(view.harness_reason_codes[0])["detail"] == CRITERION_DETAIL
    # 产品码：这一档有自己的码（`delivered_without_criteria` → `turn_delivered_without_criteria`），
    # 不与第四态 `failed · verification_inconclusive` 共用——共用时落盘的 `reasonCodes`
    # 解释不了同一个码为什么一半是 `failed`（2026-12-10 修）。
    assert view.reason_codes == (reason.REASON_DELIVERED_WITHOUT_CRITERIA,)
    assert reason.REASON_VERIFICATION_INCONCLUSIVE not in view.reason_codes
    assert reason.REASON_STATE_UNKNOWN not in view.reason_codes
    # 正文来自 durable 交付：重开/换面板读的是同一份（不是 display 草稿）。
    assert view.body == ANSWER_TEXT
    assert view.answer_text == ANSWER_TEXT


def test_the_fifth_terminal_offers_no_failure_retry_and_no_phase_words():
    """不触发失败重试提示；不造假任何验证阶段词（阶段只能来自真实阶段事件）。"""
    view = _fifth_terminal_view()
    assert view.can_retry is False
    assert view.recovery_kind == ""
    assert view.recovery_offer().show is False
    blob = f"{view.summary}\n{view.summary_detail}\n{view.answer_text}"
    for phase_word in ("正在验证", "验证结束", "验证通过", "正在核对", "核对结果"):
        assert phase_word not in blob, phase_word
    # 这一轮从没发生过验证：既没有验证事件，也没有验证引用。
    assert view.verification_status != proj.VERIFICATION_VERIFIED


def test_the_bubble_gets_its_own_terminal_verb():
    """气泡不许走 `fail`（画成事故），也不许贴核验标签（用户口径 2026-11-24）。

    第五态 `delivered_unverified` 是「这一轮没声明 verifySpec」的内核事实。它原来被映射成
    独立的 `unverified` 档，结论行写「已答复，未独立核验。」——于是**每一句普通回答**都带
    一条"我刚说的话没经过验证"。用户原话：「这是用户看的，不是给你我看的状态机」。

    现在按 Kimi Code 参考 §3.2（助手正文就是字，没有卡片、没有状态行）走 `finish`：
    `finish()` 只摆正文 + 收起步骤 + 置 QSS `state=done`，**不写任何文字**，
    所以它既没有画成事故，也没有声称"完成"——第三条路仍然是第三条路。
    """
    from pet.assistant import harness_lane as lane_mod

    assert lane_mod.bubble_terminal_verb(_fifth_terminal_view()) == "finish"


# ---------------------------------------------------------------- 2. job 与卡片（步骤 9）
def test_the_fifth_terminal_keeps_its_neutral_status_in_headless():
    view = _fifth_terminal_view()
    outcome = session_mod.outcome_from_view(view)
    assert outcome.status == "delivered_unverified"
    assert outcome.code == view.outcome_code
    assert outcome.text == ANSWER_TEXT
    assert outcome.digest == view.projection_digest
    assert outcome.view is view


@pytest.mark.parametrize("state,code,expected", [
    ("completed", "completed_verified", "completed"),
    ("cancelled", "user_cancelled", "stopped"),
    ("failed", "verification_failed", "failed"),
])
def test_headless_existing_terminal_mappings_still_follow_durable_events(state, code, expected):
    projection = proj.HarnessProjection()
    projection.apply(_terminal_event(1, state=state, codes=[{"code": code}]))
    view = projection.snapshot()
    outcome = session_mod.outcome_from_view(view)
    assert outcome.status == expected
    assert outcome.code == view.outcome_code


def test_the_fifth_terminal_is_its_own_job_status():
    view = _fifth_terminal_view()
    job = view.job_view()
    assert job["status"] == jobs_mod.STATUS_DELIVERED_UNVERIFIED
    assert job["status"] not in (jobs_mod.STATUS_DONE, jobs_mod.STATUS_FAILED)
    assert jobs_mod.STATUS_DELIVERED_UNVERIFIED in jobs_mod.STATUSES
    assert jobs_mod.STATUS_DELIVERED_UNVERIFIED in jobs_mod.TERMINAL_STATUSES
    assert job["terminal_state"] == "delivered_unverified"
    assert job["progress_state"] == proj.PROGRESS_ENDED
    assert job["note"] == "", "终态记录不许还写着「正在…」"
    assert job["error"] == "", "这一档没有失败原因：塞进 error 会被卡片当失败渲染"
    assert job["summary"] == DELIVERED_STATE


def test_the_job_card_says_the_same_sentence_and_survives_a_round_trip(tmp_path):
    """卡片文案与状态行同源；序列化 → 反序列化之后仍是第五态。"""
    view = _fifth_terminal_view()
    root = tmp_path / "jobs"
    registry = jobs_mod.JobRegistry(root)
    snapshot = registry.register("session-1", "turn:t1", "turn",
                                 title="整理四份材料", turn_id="turn:t1")
    assert snapshot is not None
    record = {"session_id": snapshot.session_id,
              "job_id": snapshot.job_id,
              "owner": snapshot.owner}
    assert jobs_mod.settle_turn(registry, record, jobs_mod.STATUS_DELIVERED_UNVERIFIED,
                               summary=view.summary) is True
    settled = registry.jobs("session-1")[0]
    assert settled.status == jobs_mod.STATUS_DELIVERED_UNVERIFIED
    assert settled.is_terminal is True
    assert settled.error == ""
    # 卡片那一格与状态行是同一句话（同一个常量派生，不各写一套）。
    assert jobs_ui_mod.status_text(settled) == DELIVERED_STATE.rstrip("。")
    assert "已完成" not in jobs_ui_mod.status_text(settled)
    assert "失败" not in jobs_ui_mod.status_text(settled)
    assert jobs_ui_mod.outcome_text(settled) == DELIVERED_STATE
    assert "已完成" not in jobs_ui_mod.outcome_text(settled)
    assert "失败" not in jobs_ui_mod.outcome_text(settled)

    # 存取往返：一个**全新的**注册表从侧车里读回同一条记录，状态一位不变。
    reopened = jobs_mod.JobRegistry(root)
    rows = reopened.jobs("session-1")
    assert [row.status for row in rows] == [jobs_mod.STATUS_DELIVERED_UNVERIFIED]
    assert rows[0].is_terminal is True
    assert jobs_ui_mod.status_text(rows[0]) == DELIVERED_STATE.rstrip("。")
    # 终态不可变：迟到的"好消息"不许把它翻成已完成。
    assert reopened.finish("session-1", rows[0].job_id, ok=True) is False
    assert reopened.jobs("session-1")[0].status == jobs_mod.STATUS_DELIVERED_UNVERIFIED


def test_the_job_notice_does_not_claim_the_work_was_done():
    """后台通知也不许说「做完了」：这一档只证明答复已经交付。"""
    body = jobs_mod._event_body(jobs_mod.STATUS_DELIVERED_UNVERIFIED, "整理四份材料")
    assert "做完了" not in body, body
    assert "没做成" not in body, body
    assert DELIVERED_STATE.rstrip("。") in body, body
    assert jobs_mod._event_outcome(jobs_mod.STATUS_DELIVERED_UNVERIFIED) == ""


def test_the_turn_notice_keeps_one_full_stop_and_one_tail():
    """回合通知 = 结论句 + 动作尾巴：这一档的句子**自带句号**，不许拼成「。，点一下…」。

    两条入口都要同一句：给了 `summary`（投影那一句）与只给码（`_body`）。修前
    `_body` 一路没有 `build_notice` 那条"只收一次标点"的规则，于是这一档会印出
    「已答复，未独立核验。，点一下回到那一轮结果」。
    """
    tail = "，点一下回到那一轮结果"
    with_summary = notify_mod.build_notice(
        code=reason.REASON_DELIVERED_WITHOUT_CRITERIA, summary=DELIVERED_STATE).body
    by_code = notify_mod._body("", reason.REASON_DELIVERED_WITHOUT_CRITERIA)
    assert with_summary == by_code == DELIVERED_STATE.rstrip("。") + tail, (
        with_summary, by_code)
    assert "。，" not in with_summary
    # 反向：这一档的句子确实带句号（否则上面那条断言退化成"什么都没测"）。
    assert DELIVERED_STATE.endswith("。")
    # 别的码一个字都没被这条规则改动（它们的句子本来就不带句号）。
    assert notify_mod._body("", reason.REASON_FAILED) == "这一轮没做成" + tail


# ---------------------------------------------------------------- 3. 默认判据（步骤 7）
class _Config:
    """最小配置替身（`_get` 只问 `.get(key, default)`）。"""

    def __init__(self, **values) -> None:
        self._values = values

    def get(self, key, default=None):
        return self._values.get(key, default)


def test_no_criterion_configured_means_no_verify_spec(tmp_path):
    """缺省 / 空白 / off 一律不声明 VerifySpec（**不是**产物档）。"""
    workspace = tmp_path / "workspace"
    assert session_mod.verification_default(_Config(), workspace) is None
    assert session_mod.verification_default(
        _Config(assistant_harness_verify=""), workspace) is None
    assert session_mod.verification_default(
        _Config(assistant_harness_verify="   \n\t "), workspace) is None
    for off in ("off", "OFF", "none", "false", "0", "no"):
        assert session_mod.verification_default(
            _Config(assistant_harness_verify=off), workspace) is None, off
    # 反向：它也不再是那个"缺省就补"的产物档。
    assert session_mod.verification_default(_Config(), workspace) != {
        "mode": session_mod.VERIFY_MODE_ARTIFACTS}


def test_an_explicit_command_is_kept_verbatim(tmp_path):
    """用户显式声明的判据就是判据（一个字都不改写）。"""
    workspace = tmp_path / "workspace"
    listed = session_mod.verification_default(
        _Config(assistant_harness_verify='["cmd", "/c", "pytest", "-q"]'), workspace)
    assert listed == {"command": ["cmd", "/c", "pytest", "-q"],
                      "cwd": str(workspace), "expectExitCode": 0}
    line = session_mod.verification_default(
        _Config(assistant_harness_verify="cmd /c exit 0"), workspace)
    assert line == {"command": ["cmd", "/c", "exit", "0"],
                    "cwd": str(workspace), "expectExitCode": 0}


@pytest.mark.parametrize("broken", ['["cmd", "/c"', "[]", '["cmd", 5'])
def test_a_broken_criterion_is_refused_instead_of_becoming_none(broken, tmp_path):
    """畸形命令必须**可见拒绝**：返回 None 等于让第五态吞掉一个配置错误。"""
    workspace = tmp_path / "workspace"
    with pytest.raises(session_mod.VerifyConfigError) as caught:
        session_mod.verification_default(
            _Config(assistant_harness_verify=broken), workspace)
    message = str(caught.value)
    assert "写坏了" in message, message
    assert "assistant_harness_verify" in message, message
    assert "没有提交" in message, message
    # 它是 ValueError 的一种（既有调用方用 ValueError 兜底的写法仍然成立）。
    assert isinstance(caught.value, ValueError)


# ---------------------------------------------------------------- 4. 反向（不许中性化）
def test_an_explicit_artifacts_turn_with_no_artifacts_still_fails():
    """显式 artifacts + 零产物 → **仍是 failed**（裁决 §5 最后一条）。"""
    view = _failed_artifacts_view()
    assert view.terminal_state == proj.TERMINAL_FAILED
    assert view.outcome == "failed"
    assert view.verification_status == proj.VERIFICATION_FAILED
    assert view.progress_state == proj.PROGRESS_ENDED
    assert view.job_view()["status"] == jobs_mod.STATUS_FAILED
    assert view.job_view()["error"] == view.summary
    assert view.summary == report_mod.state_text_for(reason.REASON_FAILED)
    assert view.summary != DELIVERED_STATE
    assert view.summary_kind == "failed"


# ------------------------------------------------- 5. 每个呈现面都说同一件事（步骤 7 收尾）
def test_the_two_kinds_of_no_criterion_are_worded_differently():
    """「什么都没写」与「显式关掉」是**两句不同的人话**，不是一个「已关掉」。

    修前 `verify_mode_facts` 把"没配"也显示成「已显式关掉独立验证（off/none/false/0/no）」
    ——那是替用户承认一件他没做过的事。两档对 Harness 一样（都不声明 VerifySpec），
    对用户不一样，所以这里钉住四个字面：
    """
    from pet.assistant import settings as settings_mod

    unset_mode, unset_text = settings_mod.verify_mode_facts(_Config())
    off_mode, off_text = settings_mod.verify_mode_facts(
        _Config(assistant_harness_verify="off"))
    assert unset_mode != off_mode
    assert (unset_mode, off_mode) == (settings_mod.VERIFY_MODE_UNSET,
                                      settings_mod.VERIFY_MODE_OFF)
    assert unset_text != off_text
    # 没配：说"没有设置验证"；不许说成"你已经关掉了"，也不出现内核词汇
    assert "没有设置验证" in unset_text, unset_text
    assert "不做额外检查" in unset_text, unset_text
    assert "未独立核验" not in unset_text and "判据" not in unset_text, unset_text
    assert "已关闭验证" not in unset_text, unset_text
    assert "off/none/false/0/no" not in unset_text, unset_text
    # 缺省不再声称产物档（W30-N07：产品不替用户补一份 artifacts）
    assert "产物档" not in unset_text, unset_text
    # 显式关：说"你已经关掉了"，并写出那几个取值
    assert "已关闭验证" in off_text, off_text
    assert "没有设置验证" not in off_text, off_text
    # 空白也是"什么都没写"（不是"关掉了"）
    assert settings_mod.verify_mode_facts(
        _Config(assistant_harness_verify="  \n\t "))[0] == settings_mod.VERIFY_MODE_UNSET
    # 显式命令是第三档，与前两档都不同
    mode, text = settings_mod.verify_mode_facts(
        _Config(assistant_harness_verify='["cmd","/c","exit","0"]'))
    assert mode == "command", (mode, text)
    assert "exit" in text, text


def test_a_broken_criterion_only_breaks_its_own_row(tmp_path):
    """判据写坏只坏那一行：其余能力照常可读（不是"整份清单读不出来"）。"""
    from pet.assistant import settings as settings_mod
    from pet.assistant.settings import AssistantSettingsDrawer

    cfg = Config(base=tmp_path / "config-root")
    # conftest 给每个用例设了 `DSH_PET_ASSISTANT_ENGINE=off`（既有用例按进程内引擎写），
    # 这里要看 Harness 那一行，所以显式钉住引擎（配置优先于 env）。
    cfg.set("assistant_harness_engine", "pipe")
    healthy = {row.name: row for row in settings_mod.capability_inventory(cfg)}
    # 出厂（没配判据）= 未配置：既不是"启用"，也不是"你关掉了"
    assert healthy["验证方式"].state == settings_mod.CAPABILITY_UNCONFIGURED, (
        healthy["验证方式"].state)

    cfg.set("assistant_harness_verify", '["cmd", "/c"')
    # 它真的写坏了（这一轮不会提交）——清单侧仍然不许整份倒掉
    with pytest.raises(session_mod.VerifyConfigError):
        session_mod.verification_default(cfg, tmp_path / "workspace")

    rows = settings_mod.capability_inventory(cfg)      # 不许抛
    by_name = {row.name: row for row in rows}
    assert set(by_name) == set(healthy), "写坏了不该让别的行消失"
    broken = by_name["验证方式"]
    assert broken.state == settings_mod.CAPABILITY_UNAVAILABLE, broken
    assert "写坏了" in broken.detail, broken.detail
    assert "原值" in broken.detail, f"写坏了要带原文：{broken.detail}"
    assert "一行命令" in broken.detail or "JSON" in broken.detail, (
        f"写坏了要带改法：{broken.detail}")
    # 其余行逐行与健康状态一模一样（照常可读，不是"读不出来"）
    for name, row in healthy.items():
        if name == "验证方式":
            continue
        assert by_name[name] == row, name

    # 用户真的看得见的那一面（设置抽屉里那一行）：只有那一条说写坏了
    text = settings_mod.capability_inventory_text(cfg)
    assert "写坏了" in text, text
    for name in healthy:
        assert name in text, f"清单少了 {name}：{text}"
    # 同一个抽屉里"现在真正生效的三项"那一行也不许陪着倒掉（判据坏只坏验证那一格）
    scope = settings_mod.harness_scope_hint(cfg)
    assert "写坏了" in scope, scope
    assert "ask" in scope, scope
    # 「单回合最长」这一项已在 2026-11-30 删除（终态等待改成事件空闲阈值 + 墙钟兜底），
    # 摘要里就不该再出现那个 1800：断言从"含 1800"翻成"不含 1800"，防止旧概念复活。
    assert "1800" not in scope, f"单回合最长已删除，摘要不该再提它：{scope}"
    drawer = AssistantSettingsDrawer(cfg)
    try:
        assert "assistant_capability_inventory" not in drawer.rows
        assert "**" not in text, text
    finally:
        drawer.deleteLater()


def test_the_fifth_terminal_gets_no_retry_action_in_the_state_row():
    """第五态的状态行**不给**动作位：它没有失败，一枚「再跑一次」会把它说成没做成。

    修前这里按 `summary_kind=inconclusive` 摆出一枚「再跑一次」，而同一份投影
    `can_retry=False`、`recovery_kind=""`（不给恢复卡）——同一屏自相矛盾。
    """
    view = _fifth_terminal_view()
    assert view.summary_kind == report_mod.DELIVERED_UNVERIFIED_KIND
    assert view.can_retry is False
    assert view.recovery_offer().show is False
    assert report_mod.retry_action_text(view.summary_kind) == ""
    assert report_mod.retry_action_detail(view.summary_kind) == ""
    # 第五终态自己的档名也必须是"不给"（将来谁把它当 kind 传进来都成立）
    assert report_mod.retry_action_text(report_mod.DELIVERED_UNVERIFIED_KIND) == ""
    assert report_mod.DELIVERED_UNVERIFIED_KIND in report_mod.NO_ACTION_KINDS
    # 反方向：第四态（有判据却给不出结论）是**真失败**，重试入口必须留着。
    # 这一条守住"别把失败静音"——它曾经因为两档共用 `inconclusive` 被一起收掉过。
    # 反方向：第四态（有判据却给不出结论）是**真失败**，它在 `NO_ACTION_KINDS` 之外，
    # 所以 `state_row` 仍会摆出重试入口。这一条守住"别把失败静音"——它曾经因为
    # 两档共用 `inconclusive` 被一起收掉过。
    assert report_mod.INCONCLUSIVE_KIND not in report_mod.NO_ACTION_KINDS

    from pet.assistant.state_row import StateAction

    action = StateAction(on_retry=lambda: None, can_retry=lambda: True)
    try:
        # 即便"上一句还在"（可重试探针为真），这一档也不许出现控件
        action.sync(view.summary_kind)
        assert action.isHidden() is True, "中性档不许出现重试按钮"
        assert action.text() == ""
        assert action.toolTip() == ""
        assert action.accessibleName() == ""
        # 反向：失败 / 停下照旧给（没有为了这一档把动作位整个关掉）
        action.sync("failed")
        assert action.isHidden() is False
        assert action.text() == report_mod.RETRY_ACTION_TEXT
        assert action.accessibleName() == report_mod.RETRY_ACTION_TEXT
        action.sync("stopped")
        assert action.text() == report_mod.STOPPED_RETRY_ACTION_TEXT
    finally:
        action.deleteLater()
