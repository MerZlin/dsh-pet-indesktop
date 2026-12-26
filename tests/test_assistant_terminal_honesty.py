# -*- coding: utf-8 -*-
"""两条真机上"话没说对"的产品措辞（2026-11-30）。

两条都不是猜的，是真实 provider 跑出来的终态：

1. **活干完了，界面说"失败"**。鱼群任务（两个子任务）的产物全对（`out/a.txt`=`1`、
   `out/b.txt` 是首行原文），终态却是 `failed · verification_inconclusive`。那个原因码是
   **刻意设计**（`crates/pet-loop/src/runner/finish.rs:1124`："a turn nothing judged"——
   没有任何东西判定过它，不许冒充完成），Rust 侧不动。错在展示：产品把它当失败显示，
   于是用户读不出"没做成"与"做成了但没有判据确认"的区别。
2. **预算用完了，报成网络故障**。同族任务的首次跑（`--max-requests 12`）真实原因是
   `RequestRejected: parent budget: the task budget is spent: 1 more request(s) were
   wanted, 0 left in the pool`（两个子任务共享父预算），却只记了
   `reasonCodes=['provider_error']`——用户看到它就去查网络、去重试，而真正该做的是加预算。

本文件只钉**产品这一侧**的两件事：措辞与归类。诚实性一条都不动：四值仍是 `failed`、
`terminal_state` 原样、原因码原样、`verification_inconclusive` **不许**被改成 `completed`。

修复前的两条红（本文件在旧实现下必然失败）：

* `test_an_unjudged_turn_is_never_labelled_a_failure`：job 状态是 `STATUS_FAILED`，卡片
  徽标写「失败」、`outcome_text` 写「失败：已交付 · 未独立核验」；
* `test_a_spent_budget_is_not_narrated_as_a_provider_fault`：状态行是「这一轮没做成」，
  全文一个字都没提预算。
"""

from __future__ import annotations

from types import SimpleNamespace

from pet.assistant import harness_projection as proj
from pet.assistant import jobs as jobs_mod
from pet.assistant import jobs_ui as jobs_ui_mod
from pet.assistant import notify as notify_mod
from pet.assistant import terminal_report as report_mod
from pet.chat import terminal_reason as reason

from tests.test_harness_projection import durable, terminal

#: 真机记录里那条 detail（新码保留旧诊断原文）。
BUDGET_DETAIL = ("RequestRejected: parent budget: the task budget is spent: "
                 "1 more request(s) were wanted, 0 left in the pool")
#: 真机记录里那条「没人判过」的 detail。
INCONCLUSIVE_DETAIL = (
    "no verification spec was supplied, so nothing judged this turn's work and "
    "completion cannot be claimed")

#: 「失败」这一族在用户面前的几种写法：一个都不许出现在"没人判过"那一档上。
FAILURE_WORDS = ("失败", "没做成", "没有做成")


def _job_stub(view):
    """`job_view()` 的一份记录 → 卡片那两个纯函数要的对象（只要 `.status`/`.error` 等）。"""
    job = view.job_view()
    stub = SimpleNamespace(**job)
    stub.title = "鱼群任务"
    return stub


def _inconclusive_view():
    """`failed · verification_inconclusive`：两个子任务都做完了，但没有东西判定过它。"""
    p = proj.HarnessProjection()
    p.apply(durable("delivery", {
        "deliveryId": "delivery:t1",
        "contentRef": {"blobId": "blob:sha256:" + "a" * 64,
                       "digest": "sha256:" + "a" * 64,
                       "durability": "fsynced", "reachable": True, "totalBytes": 12},
        "contentDigest": "sha256:" + "b" * 64,
        "partial": True,
        "pendingItems": [INCONCLUSIVE_DETAIL],
    }, 1))
    p.apply(terminal(2, proj.TERMINAL_FAILED,
                     [{"code": "verification_inconclusive",
                       "detail": INCONCLUSIVE_DETAIL}],
                     finalizationAttempts=1))
    return p.snapshot()


def _budget_view(state=proj.TERMINAL_FAILED):
    p = proj.HarnessProjection()
    p.apply(terminal(1, state, [{"code": "budget_parent_exhausted", "detail": BUDGET_DETAIL}],
                     finalizationAttempts=1))
    return p.snapshot()


# ---------------------------------------------------------------- 第一条：没判过 ≠ 失败
def test_an_unjudged_turn_is_never_labelled_a_failure():
    """做完了但没有判据确认：卡片、徽标、通知都不许说「失败」。"""
    view = _inconclusive_view()
    # 诚实性先钉住：四值仍是 failed，原始码仍是那条 `verification_inconclusive`。
    assert view.outcome == "failed"
    assert view.terminal_state == proj.TERMINAL_FAILED
    assert [str(entry["code"]) for entry in view.harness_reason_codes] == [
        "verification_inconclusive"]
    assert view.reason_codes == (reason.REASON_VERIFICATION_INCONCLUSIVE,)

    job = view.job_view()
    assert job["status"] != jobs_mod.STATUS_FAILED, (
        "「没人判过」记成 failed，卡片徽标就会写「失败」——那是替一个不存在的判据下结论")
    assert job["status"] != jobs_mod.STATUS_DONE, "也不许被记成做成了"
    assert job["terminal_state"] == "failed", "原始终态是事实，一个字都不许改写"

    stub = _job_stub(view)
    for text in (jobs_ui_mod.status_text(stub), jobs_ui_mod.outcome_text(stub)):
        for word in FAILURE_WORDS:
            assert word not in text, f"卡片把「没人判过」说成了失败：{text!r}"
    # 用户必须读得出"做完了，但没有判据确认"：主状态说交付，徽标说没独立核验。
    state = view.summary
    for word in FAILURE_WORDS:
        assert word not in state, f"状态行把「没人判过」说成了失败：{state!r}"
    assert "结果待确认" in state, state
    assert view.delivery_status in (proj.DELIVERY_DELIVERED, proj.DELIVERY_ANSWERED)
    assert view.verification_status == proj.VERIFICATION_UNVERIFIED
    # 配色也是中性档：配失败红等于把用户的工作判成出错。
    assert view.summary_kind != "failed", view.summary_kind

    body = notify_mod.build_notice(outcome=view.outcome,
                                   code=view.reason_codes[0]).body
    for word in FAILURE_WORDS:
        assert word not in body, f"通知把「没人判过」说成了失败：{body!r}"


def test_the_unjudged_turn_does_not_hand_the_user_homework():
    """结论行只说事实，不许让用户去"声明一条检查命令"（界面里没有那个入口）。

    2026-11-21 的口径（`report_mod.PENDING_CRITERION_FIX`）：`verification` 由产品拼进
    提交，设置页也没有"教你写命令"的位置——指向不存在的入口比不说更糟。
    """
    headline = report_mod.headline_for(reason.REASON_VERIFICATION_INCONCLUSIVE)
    assert headline
    assert "声明一条检查命令" not in headline, headline
    assert "既不能说做成，也不能说没做成" in headline, headline
    assert "交付" in headline, headline
    # 这里只禁「失败」：`没做成` 在结论行里是**被否定的那一句**（"也不能说没做成"），
    # 禁掉它就会逼着把话说成两截。禁的是"把这一轮说成失败"这个断言，不是那几个字。
    assert "失败" not in headline, headline


# ---------------------------------------------------------------- 第二条：预算 ≠ 网络故障
def test_a_spent_budget_is_not_narrated_as_a_provider_fault():
    """预算被分光：状态行必须先说预算，并且**不许**往网络/服务商上引。"""
    view = _budget_view()
    assert [entry["code"] for entry in view.harness_reason_codes] == ["budget_parent_exhausted"]
    assert view.reason_codes == (reason.REASON_PARENT_BUDGET_EXHAUSTED,)

    state = view.summary
    assert "预算" in state, f"预算被分光了，状态行却一个字都没提：{state!r}"
    assert "父" in state or "父预算池" in state, f"没说清是哪个池：{state!r}"
    for wrong in ("网络", "服务商", "provider_error"):
        assert wrong not in state, f"把预算问题说成了网络/服务商故障：{state!r}"
    # 真正的原因原文与下一步都在 tooltip 里（状态行只有一行，装不下这些）。
    detail = view.summary_detail
    assert BUDGET_DETAIL in detail, detail
    assert "预算" in detail and "RequestRejected" in detail, detail
    # 恢复卡也必须说预算：同一屏上两处结论不许互相否定。
    assert view.recovery_kind == "budget", view.recovery_kind
    assert view.summary_kind != "failed", view.summary_kind


def test_a_budget_terminal_is_read_the_same_way():
    """终态是 `budget_exhausted` 时同一句话：结构化字段优先，不靠文本。"""
    view = _budget_view(proj.TERMINAL_BUDGET)
    assert "预算" in view.summary, view.summary
    assert view.recovery_kind == "budget"


def test_a_budget_terminal_without_the_detail_still_names_the_pool_category():
    """只有结构化证据（终态 `budget_exhausted`、detail 不是那条原话）时也不许说网络。"""
    p = proj.HarnessProjection()
    p.apply(terminal(1, proj.TERMINAL_BUDGET,
                     [{"code": "provider_error", "detail": "request pool refused"}],
                     finalizationAttempts=1))
    view = p.snapshot()
    assert "预算" in view.summary, view.summary
    # 池名认不出就不点名（不许猜一个池出来）。
    assert "父" not in view.summary, view.summary


def test_a_real_provider_fault_keeps_its_own_wording():
    """反向：**真的**网络/服务商故障一个字都不许被预算那一族借走。"""
    p = proj.HarnessProjection()
    p.apply(terminal(1, proj.TERMINAL_FAILED,
                     [{"code": "provider_error",
                       "detail": "stream died: connection reset by peer"}],
                     finalizationAttempts=1))
    view = p.snapshot()
    assert "预算" not in view.summary, view.summary
    assert view.summary == report_mod.state_text_for(reason.REASON_FAILED)
    assert view.recovery_kind == "failed", view.recovery_kind
    assert "预算" not in view.summary_detail, view.summary_detail


def test_a_specific_budget_code_is_never_overwritten():
    """有专门码的预算事实（时间/轮数）说的是另一件事，不许被"请求池"那一族盖掉。"""
    p = proj.HarnessProjection()
    p.apply(terminal(1, proj.TERMINAL_BUDGET,
                     [{"code": "budget_wall_clock", "detail": "wall clock budget spent"}],
                     finalizationAttempts=1))
    view = p.snapshot()
    # 这一份夹具里**没有**可交付答复（只喂了终态），所以该说「这一轮没能给出答复」；
    # 要钉的是「有专门码的事实不被请求池那一族盖掉」——码自己的那半句必须还在。
    assert view.summary.endswith("到时间了"), view.summary
    assert view.summary.startswith("这一轮没能给出答复"), view.summary
    assert "预算用完" not in view.summary, view.summary
    # 有答复时仍是同一族语气：前缀跟着交付事实走，不是被谁覆盖。
    assert report_mod.state_text_for(reason.REASON_TIME_EXHAUSTED).endswith("到时间了")
