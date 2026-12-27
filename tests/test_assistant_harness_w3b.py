# -*- coding: utf-8 -*-
"""H0-W3b 产品收口（⑤a–⑤d）的机器判据。

四条都是"同一件事有两个家"或"状态比事实乐观"的收口，判据一律钉在**能查证的位置**：

1. **⑤a 问题行的键表是唯一出处**（H0-F06/F11 的跨 lane 收尾）：`PROBLEM_FAULT` /
   `PROBLEM_APPROVAL` 修前住在 `harness_lane.py`，键表 `problem_notice.py` 里没有它们。
   键决定"谁撤掉自己那一条"，两处各有一份就会漂移；
2. **⑤b 看图声明只有一份实现**（H0-F04 的跨 lane 收尾）：`agent_headless` 与面板都在
   读 `capability_args` 的 JSON 真值，口径相同但是两份代码 —— 下一次改一处就漂；
3. **⑤c 断链之后任务不许再报"运行中"**（H0-F06 的下游）：任务中心的活动任务区把
   「未确认」画成运行中的假忙，或干脆让它消失，都是替未知下结论；
4. **⑤d 顶部带要有自己的样式**：`assistant-need-confirm*` 三个 objectName 修前取的是
   默认 QFrame，与状态行的视觉层级相同，看起来像正文而不是"需要你动手"。

所有用例都用 `Config(base=tmp_path)` 的隔离根；真实用户配置目录一个字节都不碰。
"""

from __future__ import annotations

import inspect
import os
import types
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import jobs_ui as jobs_ui_mod  # noqa: E402
from pet.assistant import problem_notice  # noqa: E402
from pet.assistant import theme  # noqa: E402
from pet import agent_headless  # noqa: E402


# ------------------------------------------------------------------ ⑤a 键表
def test_the_harness_problem_keys_live_in_the_one_key_table():
    """两个键在键表里有正式位置，lane 用的**就是**那一份（不是自己的副本）。

    修前 `harness_lane.py` 里两行 `PROBLEM_FAULT = "harness_fault"` /
    `PROBLEM_APPROVAL = "harness_approval"`：语义没错，位置不对——键表是"谁撤掉
    自己那一条"的唯一判据，键不住在表里，下一个接线的人只会再写一份字符串。
    """
    assert problem_notice.PROBLEM_FAULT, "问题行键表里必须有连接故障这一档"
    assert problem_notice.PROBLEM_APPROVAL, "问题行键表里必须有审批未确认这一档"
    assert lane_mod.PROBLEM_FAULT is problem_notice.PROBLEM_FAULT, (
        "lane 用的不是键表那一份：两处各有一份字符串就会漂")
    assert lane_mod.PROBLEM_APPROVAL is problem_notice.PROBLEM_APPROVAL

    # 键值互不相同：两条独立事实共用一个键，会让一方撤掉另一方。
    keys = [value for name, value in vars(problem_notice).items()
            if name.startswith("PROBLEM_") and isinstance(value, str)]
    assert len(keys) == len(set(keys)), f"键表里有重复的键：{sorted(keys)}"

    # 文本级钉子：lane 里不许再出现这两个键的**字面量定义**。
    source = Path(inspect.getsourcefile(lane_mod)).read_text(encoding="utf-8")
    assert 'PROBLEM_FAULT = "' not in source, "故障键又在 lane 里被重新定义了一遍"
    assert 'PROBLEM_APPROVAL = "' not in source, "审批键又在 lane 里被重新定义了一遍"


# ------------------------------------------------------------------ ⑤b 看图声明
def test_headless_asks_the_one_shared_function_whether_images_are_declared(
        monkeypatch, tmp_path):
    """headless 必须**委托**面板那一份实现，而不是自己再解析一遍 JSON。

    判据用哨兵：替换掉 `harness_session.image_input_declared` 之后，headless 必须
    原样返回哨兵值。这条断言与"两份实现看起来一样"无关——它咬的是"只有一份"。
    """
    from pet.config import Config

    sentinel = object()
    seen = []
    forwarded = []

    def fake_declared(provider, **_kwargs):
        seen.append(provider)
        forwarded.append(_kwargs)
        return sentinel

    monkeypatch.setattr(session_mod, "image_input_declared", fake_declared)

    class _Settings:
        active_config = types.SimpleNamespace(name="deepseek")

    config = Config(base=tmp_path)
    monkeypatch.setattr(config, "chat_settings", lambda: _Settings())

    declared = agent_headless._image_input_declared(config, "")
    assert declared is sentinel, (
        "headless 没有走共享实现（自己又解析了一遍 capability_args）")
    assert seen, "共享实现一次都没被调用"
    # H0-W63：声明按模型存在连接目录里，共享实现必须拿到配置才读得到同一份文档；
    # 不传就等于退回旧视觉路由——请求里声明的那一份与这句通知又会各说一套（F04）。
    assert forwarded and forwarded[0].get("config") is config, forwarded


def test_headless_still_says_nothing_when_the_script_declares_the_capability(tmp_path):
    """脚本 provider 自己声明能力：产品这一侧不替它说话（`None`）。

    这是 ⑤b 的正面守卫：委托之后，"脚本回合不说话"这个口径必须还在——否则
    headless 会拿产品设置去覆盖脚本声明的能力。
    """
    from pet.config import Config

    config = Config(base=tmp_path)
    assert agent_headless._image_input_declared(config, "/tmp/script.json") is None


def test_the_two_engines_agree_on_the_falsy_declarations():
    """没有服务商 / 读不出设置 → 两边都给 `None`（"没声明"，不是"不支持"）。"""
    class _NoProvider:
        active_config = None

    class _Config:
        @staticmethod
        def chat_settings():
            return _NoProvider()

    assert session_mod.image_input_declared(None) is None
    assert agent_headless._image_input_declared(_Config(), "") is None


# ------------------------------------------------------------------ ⑤c 未确认
def test_a_job_whose_connection_broke_stops_calling_itself_running(tmp_path):
    """断链之后那条 job 的状态是「未确认」：不是运行中，也不是终态。

    修前只有五档（queued/running/done/failed/cancelled），断链只能二选一：继续
    `running`（假忙）或者写 `failed`（替未知下结论）。修后第三档：既不占运行名额，
    也不会被当成终态结算掉。
    """
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    job = registry.register("sess-a", "turn-a", "turn", title="改 20 个文件")
    assert job is not None and job.status == jobs_mod.STATUS_RUNNING

    assert jobs_mod.mark_unconfirmed(
        registry, {"session_id": "sess-a", "job_id": job.job_id, "owner": job.owner},
        "连接中断，执行结果尚未确认") is True

    after = registry.get("sess-a", job.job_id)
    assert after is not None
    assert after.status == jobs_mod.STATUS_UNCONFIRMED, after.status
    assert jobs_mod.STATUS_UNCONFIRMED in jobs_mod.STATUSES
    assert jobs_mod.STATUS_UNCONFIRMED not in jobs_mod.TERMINAL_STATUSES, (
        "「未确认」不是第五个终态：四态仍然四个")
    assert after.is_terminal is False, "替未知下结论正是这条要修的缺陷"
    assert "未确认" in (after.note or ""), after.note


def test_an_unconfirmed_job_releases_its_running_slot_without_being_evicted(tmp_path):
    """不占运行名额（它没在跑），但也不许被清理淘汰（那条事实还没人核对）。"""
    # (1) 运行名额：一条 running 被标成未确认之后，下一条直接进 running。
    registry = jobs_mod.JobRegistry(tmp_path / "one", instance_id="slot-1")
    job = registry.register("sess-a", "turn-0", "turn", title="任务 0")
    jobs_mod.mark_unconfirmed(
        registry, {"session_id": "sess-a", "job_id": job.job_id, "owner": job.owner},
        "连接中断，执行结果尚未确认")
    nxt = registry.register("sess-a", "turn-1", "turn", title="任务 1")
    assert nxt is not None and nxt.status == jobs_mod.STATUS_RUNNING, (
        f"未确认的那条仍然占着运行名额：{getattr(nxt, 'status', None)}")

    # (2) 活动名额：撞满 `MAX_ACTIVE_PER_SESSION` 之后，未确认的那条不再占位
    #     （否则用户会连着几条断链就再也发不出新任务），而它自己**留在**注册表里。
    full = jobs_mod.JobRegistry(tmp_path / "full", instance_id="slot-1")
    jobs = [full.register("sess-a", f"turn-{index}", "turn", title=f"任务 {index}")
            for index in range(jobs_mod.MAX_ACTIVE_PER_SESSION)]
    assert all(item is not None for item in jobs)
    assert full.register("sess-a", "turn-over", "turn", title="满了") is None, (
        "夹具没把活动额度撞满，这一半就没有咬住任何东西")

    target = jobs[0]
    jobs_mod.mark_unconfirmed(
        full, {"session_id": "sess-a", "job_id": target.job_id, "owner": target.owner},
        "连接中断，执行结果尚未确认")
    seen = full.jobs("sess-a")
    assert any(item.status == jobs_mod.STATUS_UNCONFIRMED for item in seen), (
        "「未确认」的那条从注册表里消失了：事实被弄丢了")
    assert full.register("sess-a", "turn-again", "turn", title="再来一条") is not None, (
        "未确认的那条仍然占着活动名额")


def test_marking_unconfirmed_is_idempotent_and_never_rewrites_a_terminal(tmp_path):
    """重复标注只算一次；已经终态的那条不许被改成「未确认」。"""
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    job = registry.register("sess-a", "turn-a", "turn", title="改 20 个文件")
    record = {"session_id": "sess-a", "job_id": job.job_id, "owner": job.owner}
    assert jobs_mod.mark_unconfirmed(registry, record, "连接中断") is True
    assert jobs_mod.mark_unconfirmed(registry, record, "连接中断") is True
    assert jobs_mod.mark_unconfirmed(registry, None, "连接中断") is False

    other = registry.register("sess-a", "turn-b", "turn", title="另一个任务")
    assert jobs_mod.settle_turn(registry, {"session_id": "sess-a", "job_id": other.job_id,
                                      "owner": other.owner}, "done", summary="做完了") is True
    assert jobs_mod.mark_unconfirmed(
        registry, {"session_id": "sess-a", "job_id": other.job_id, "owner": other.owner},
        "连接中断") is False, "终态不许被改写成未确认"


def test_the_task_strip_does_not_paint_an_unconfirmed_job_as_running(tmp_path):
    """活动任务区（「正在跑 · N」）不把「未确认」算作正在跑，也不把它画成运行中。"""
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    job = registry.register("sess-a", "turn-a", "turn", title="改 20 个文件")
    jobs_mod.mark_unconfirmed(
        registry, {"session_id": "sess-a", "job_id": job.job_id, "owner": job.owner},
        "连接中断，执行结果尚未确认")

    after = registry.get("sess-a", job.job_id)
    assert jobs_ui_mod.is_active(after) is False, (
        "「正在跑 · 1 个任务」把一条没在跑的任务算进去了")
    assert jobs_ui_mod.status_text(after) == "未确认", (
        f"任务记录里它必须叫「未确认」，不是原样的状态字：{jobs_ui_mod.status_text(after)!r}")


# ------------------------------------------------------------------ ⑤d 样式
def test_the_need_confirm_bar_has_its_own_style():
    """顶部那条带子的三个 objectName 都在样式表里有专属规则。

    修前它们取默认 QFrame 外观：与状态行同一层级，用户看不出"这是一件要你动手的事"。
    """
    qss = (Path(theme.__file__).resolve().parent / theme.QSS_NAME).read_text(encoding="utf-8")
    for name in (lane_mod.NEED_CONFIRM_OBJECT,
                 lane_mod.NEED_CONFIRM_TEXT_OBJECT,
                 lane_mod.NEED_CONFIRM_JUMP_OBJECT):
        assert f"#{name}" in qss, f"样式表里没有 #{name} 的规则"
    # 三个 objectName 互不相同（同一个名字写两遍等于没写）。
    names = {lane_mod.NEED_CONFIRM_OBJECT, lane_mod.NEED_CONFIRM_TEXT_OBJECT,
             lane_mod.NEED_CONFIRM_JUMP_OBJECT}
    assert len(names) == 3

