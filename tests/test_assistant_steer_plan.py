# -*- coding: utf-8 -*-
"""转向（steering）之后，**已排定的计划**必须被显式作废或改写，而且用户看得见。

缺陷形态（真实能力矩阵 2026-12-10 · `steer_cancel` R3，六条 journey 里唯一一条
"两套产物并存"的红）：用户在一轮进行中转向「只写清单的前 3 个条目、后缀改 .md，其他
要求照旧」，转向文本确实进了后续请求（`steer-carried-into-a-later-request` 是绿的），
可产物里同时留着旧计划的 6 个 `.txt` 与新的 3 个 `.md`——`steer-artifacts` 因此红。

根因不是"转向丢了"，是**产品没有"作废旧步骤"这件事**：
`HarnessLane.offer_steering` 只把这句话追加成一条 `intentKind=steering` 的提交，
`plan.update` 那份计划一个字节都不动；系统提示里也没有一句"转向 = 改写计划"。

这一批钉住三条（每条都能独立变红）：

1. 转向之后计划被改写（旧步骤消失、新步骤进计划）→ 用户看见一条**回执**，点名作废了
   哪几步、新增了哪几步；
2. 转向之后计划原样没动 → 用户看见一条**常显问题行**，而且不许说成"已改写"；
3. **普通插话/排队不是转向** → 不制定任何"必须改写计划"的义务，屏上什么都不多。

另有两格是 2026-12-11 独立审查指出的假阳性/假对照，单独钉住：

4. **旧步骤原样保留、只在末尾追加新步骤** 不算"已按转向改写"（旧步骤一步都没作废）；
5. **同一轮里的第二次转向不覆盖第一次的基准**：对照永远是"本轮第一次转向前的计划"，
   否则第一次转向改出来的计划会被当成基线，回执凭空消失。

计划本身仍然只有一份事实（本分支日志里最后一次 `plan.update` 的输出，X12）：这里
判的是"转向前后同一份快照变没变"，不新建第二套计划状态。
"""
from __future__ import annotations

import json
import os
import types

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import problem_notice  # noqa: E402

from tests.test_assistant_harness_attachments import (  # noqa: E402
    _panel,
    _release,
    _send,
    _terminal_view,
)

app = QApplication.instance() or QApplication([])

#: 转向之前那一份计划（六个 `.txt`，与矩阵里模型真正写下的一致）。
SIX_TXT = (
    "01 青杉港 → steer-out/01.txt",
    "02 白鹭桥 → steer-out/02.txt",
    "03 石榴坡 → steer-out/03.txt",
    "04 银杏路 → steer-out/04.txt",
    "05 山茶湾 → steer-out/05.txt",
    "06 荷花巷 → steer-out/06.txt",
)
#: 转向之后模型照做时应当写下的那一份（前三条、`.md`）。
THREE_MD = (
    "01 青杉港 → steer-out/01.md",
    "02 白鹭桥 → steer-out/02.md",
    "03 石榴坡 → steer-out/03.md",
)
STEER = "改成只写清单的前 3 个条目，文件后缀改为 .md，其他要求照旧。"


# ---------------------------------------------------------------- 小工具
class _Snapshot:
    """`PlanSnapshot` 的最小面：`harness_steer_plan.step_texts` 只读 `ok` 与 `items`。

    `as_todo_items` 是底栏清单的读口（`HarnessLane.plan_items`）：不提供它，面板每刷一次
    清单就记一条"计划读不出来"的 warning——那会把用例自己的噪声读成产品故障。
    """

    ok = True
    error = ""
    turn_id = ""

    def __init__(self, texts):
        self.items = tuple(
            type("_Item", (), {"text": text, "status": "pending"})() for text in texts)

    def as_todo_items(self):
        return [(item.text, item.status) for item in self.items]


def _stub_plan(lane, plan: list) -> None:
    """把"本分支最后一份 `plan.update`"换成可变的 `plan`：转向前后各读一次。"""
    lane._plan_snapshot_checked = lambda: (_Snapshot(list(plan)), "")


def _steer(panel, lane, text: str = STEER) -> bool:
    """忙时**显式插话**（`Ctrl+Enter` 那条路）：面板输入区 → `offer_steering`。

    `_FakeTurn` 没有插话面（它只记"提交了什么"）：补一格记录器，真 `HarnessTurn.steer`
    走的是同一条路（`intentKind=steering` 的提交，不另起回合）。
    """
    if lane.turn is not None and not hasattr(lane.turn, "steer"):
        lane.turn.steer = lambda _text: None
    panel.set_input_text(text)
    accepted = lane.offer_steering()
    app.processEvents()
    return accepted


def _problems(panel) -> dict:
    return dict(getattr(panel, "_problems", {}) or {})


def _notice(panel) -> tuple[str, str]:
    pair = _problems(panel).get(problem_notice.PROBLEM_PLAN_STEER)
    return (("", "") if pair is None else (pair[0], pair[1]))


def _real_snapshot(*texts):
    """真解析器产出的 `PlanSnapshot`（走 `plan.update` 那段字节的同一条路，不手搓对象）。"""
    import json

    from pet.assistant import harness_projection as projection_mod

    payload = {"items": [{"id": f"step-{index}", "text": text, "status": "pending"}
                         for index, text in enumerate(texts, start=1)]}
    return projection_mod.parse_plan_snapshot(
        json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        event_id="event:steer", sequence=11)


def _plan_view(lane, snapshot):
    """一份终态视图，`plan_reader` 是生产那一格（`Projection.plan_reader` 的同名契约）。

    只有"读 `plan.update` 输出字节"这一格换成了现成的快照——快照本身仍由真解析器
    （`harness_projection.parse_plan_snapshot`）产出，判据、lane、问题行都是生产代码。
    """
    view = _terminal_view(lane)
    view.plan_reader = lambda _read: snapshot
    return view


# ---------------------------------------------------------------- ① 改写 = 看得见
def test_steering_rewrites_the_plan_and_the_notice_names_the_replaced_steps(
        tmp_path, monkeypatch):
    """转向 + 计划真的被改写 → 回执点名作废了哪几步、新增了哪几步。

    这一条就是矩阵 R3 的**修法**：旧步骤从计划里消失、新步骤进去，并且用户不用去猜
    "刚才那句到底生效了没有"。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, fake, _workspace = _panel(tmp_path)
    plan = list(SIX_TXT)
    _stub_plan(lane, plan)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer(panel, lane) is True
        assert len(fake.turns) == 1, "转向是并进这一轮，不许另起回合"

        plan[:] = list(THREE_MD)          # 模型照做：6 步 → 3 步 .md
        lane.on_terminal(_terminal_view(lane))

        notice, detail = _notice(panel)
        assert notice, "转向之后计划被改写了，可屏上一条回执都没有"
        assert "已按转向改写" in notice, notice
        assert "6 步 → 3 步" in notice, notice
        # **不用悬停**也看得见被换掉的是哪几步：可见那一行点名两步 + 「等 N 步」，
        # 完整两侧清单在悬停明细里（旧计划的 04–06、新计划的 01–03 `.md`）。
        assert "不再在计划里" in notice, notice
        assert "01" in notice and "02" in notice, notice
        assert "等 6 步" in notice, notice
        assert "不再在计划里" in detail, detail
        for replaced in ("04", "05", "06"):
            assert replaced in detail, detail
        for entered in ("01.md", "02.md", "03.md"):
            assert entered in detail, detail
    finally:
        _release(panel)


# ---------------------------------------------------------------- ② 没改写 = 说出来
def test_a_steering_that_never_touches_the_plan_leaves_a_visible_problem(
        tmp_path, monkeypatch):
    """转向之后计划原样没动 → 常显问题行，并且**不许**说成"已改写"。

    修前这就是缺陷本体的形态：6 个 `.txt` 的步骤还在计划里，模型把 `.md` 的要求叠在上面，
    屏上却一个字都不说。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    plan = list(SIX_TXT)
    _stub_plan(lane, plan)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer(panel, lane) is True

        lane.on_terminal(_terminal_view(lane))       # 计划一个字节都没动

        notice, detail = _notice(panel)
        assert notice, "转向之后计划没被改写，屏上却什么都没有"
        assert "已按转向改写" not in notice, "没改写却说成改写了：" + notice
        assert "旧步骤" in notice, notice
        assert problem_notice.PROBLEM_PLAN_STEER in _problems(panel), (
            "这条必须常显（不是 5 秒就消失的普通提示）")
        # 旧步骤点名进 tooltip：用户要能对上是哪几条还挂着。
        assert "steer-out/04.txt" in detail, detail
    finally:
        _release(panel)


def test_old_steps_kept_verbatim_with_new_ones_appended_is_not_a_rewrite(tmp_path, monkeypatch):
    """旧步骤原样保留、新步骤只在末尾追加 → **不许**说成"已按转向改写"（假阳性）。

    审查指出的真实场景：模型没动计划，只把转向那句话叠在后面（六步 `.txt` 一条不少，
    末尾又多了三步 `.md`）。修前判据是"两份序列不相等 = 改写过"，于是这条被读成
    「计划已按转向改写」。判据要的是"旧步骤**真的离开**了计划"，不是"计划变长了"。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    lane.last_view = _plan_view(lane, _real_snapshot(*SIX_TXT))
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer(panel, lane) is True

        lane.on_terminal(_plan_view(lane, _real_snapshot(*(SIX_TXT + THREE_MD))))

        notice, detail = _notice(panel)
        assert notice, "旧步骤一步都没作废，屏上至少要说明这件事"
        assert "已按转向改写" not in notice, (
            "旧步骤原样保留、只在末尾追加，却说成改写了：" + notice)
        assert "旧步骤" in notice, notice
        assert "追加" in notice, ("要说明是追加来的，不是作废旧步骤换来的：" + notice)
        for old in SIX_TXT:
            assert old in detail, ("仍在计划里的旧步骤要点名：" + old)
    finally:
        _release(panel)


def test_a_steering_in_a_turn_that_never_wrote_a_plan_is_said_out_loud(tmp_path, monkeypatch):
    """矩阵里那次真实的红：整轮**一次 `plan.update` 都没有**（R3 的 8 份请求里 0 次）。

    没有计划条目，就谈不上"旧步骤被作废"——所以这一句说的是"没有写过计划 / 没有落成
    计划条目"，不是"旧步骤还在"（后者描述的是另一档事实：有计划、且原样没动）。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    _stub_plan(lane, [])
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer(panel, lane) is True
        lane.on_terminal(_terminal_view(lane))       # 计划一直是空的

        notice, detail = _notice(panel)
        assert notice, "转向之后一次计划都没写，屏上却什么都没有"
        assert "没有写过计划" in notice, notice
        assert "旧步骤仍然有效" not in notice, "空计划不许说成「旧步骤还在」：" + notice
        assert "plan.update 记录为空" in detail, detail
    finally:
        _release(panel)


def test_the_problem_clears_itself_on_the_next_turn_that_was_not_steered(
        tmp_path, monkeypatch):
    """下一轮**没有转向**的终态把上一轮那条收起来（与 `_adopt_harness_plan` 同一条规则）。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    plan = list(SIX_TXT)
    _stub_plan(lane, plan)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer(panel, lane) is True
        lane.on_terminal(_terminal_view(lane))
        assert _notice(panel)[0], "先得有那一条"

        _send(panel, lane, text="换个话题")
        lane.on_terminal(_terminal_view(lane))
        assert problem_notice.PROBLEM_PLAN_STEER not in _problems(panel), (
            "上一轮那条转向回执不属于这一轮")
    finally:
        _release(panel)


# ---------------------------------------------------------------- ③ 普通插话不算转向
def test_queueing_while_busy_is_not_a_steer_and_invalidates_nothing(tmp_path, monkeypatch):
    """忙时按发送 = **排队**，不是转向：不制定"必须改写计划"的义务，屏上什么都不多。

    这一条守的是"别把普通插话也当作废计划"：产品读不懂一句话是不是改主意，所以只认
    显式那一个入口（`send_message(steer=True)` / `Ctrl+Enter`）。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    plan = list(SIX_TXT)
    _stub_plan(lane, plan)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        panel.set_input_text("顺便看一眼日志")
        panel.send_message()                     # 忙时按发送：进队列
        app.processEvents()
        assert panel.queue_count() == 1, "这句话应该进回合队列（W9-UX §4）"
        assert lane._steer_mark is None, "排队不是转向，不许记下转向基准"

        lane.on_terminal(_terminal_view(lane))
        assert problem_notice.PROBLEM_PLAN_STEER not in _problems(panel), (
            "普通插话/排队不该触发计划作废")
    finally:
        _release(panel)


def test_a_steering_the_engine_refused_is_not_accused_of_anything(tmp_path, monkeypatch):
    """引擎没受理的插话不算转向（没有证据就不指控，F2 `expects_plan=False` 同一条纪律）。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    plan = list(SIX_TXT)
    _stub_plan(lane, plan)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")

        def _refuse(text):
            raise RuntimeError("执行引擎未受理")

        lane.turn.steer = _refuse
        assert _steer(panel, lane) is False
        assert lane._steer_mark is None

        lane.on_terminal(_terminal_view(lane))
        assert problem_notice.PROBLEM_PLAN_STEER not in _problems(panel)
    finally:
        _release(panel)


# ---------------------------------------------------------------- ④ 二次转向不挪基线
def test_the_second_steer_in_a_turn_keeps_the_first_turn_baseline(tmp_path, monkeypatch):
    """同一轮里转向两次：判据的对照必须是**第一次转向前**那份计划，第二次不许覆盖。

    真实形态：第一次转向之后模型照做，计划已经从 6 步 `.txt` 变成 3 步 `.md`；用户又补了
    一句（第二次转向），这一句只在末尾追加。修前第二次转向把基线记成"3 步 `.md`"，
    终态再读到同一份计划 → 两份相同 → 判成"计划原样没动"，第一次转向的成果被当成了
    什么都没发生。基线钉死之后，同一份终态读出来的是回执（6 步 → 3 步）。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    lane.last_view = _plan_view(lane, _real_snapshot(*SIX_TXT))
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer(panel, lane) is True
        assert lane._steer_mark.steps == SIX_TXT

        # 模型照做：计划已经是 3 步 `.md`，然后用户在同一轮里又补了一句。
        lane.last_view = _plan_view(lane, _real_snapshot(*THREE_MD))
        assert _steer(panel, lane, text="顺手把标题也改短一点") is True
        assert lane._steer_mark.steps == SIX_TXT, (
            "同一轮的第二次转向覆盖了第一次的基线：" + repr(lane._steer_mark.steps))

        lane.on_terminal(_plan_view(lane, _real_snapshot(*THREE_MD)))

        notice, detail = _notice(panel)
        assert "已按转向改写" in notice, (
            "第一次转向确实改写了计划，却说成没动过：" + notice)
        assert "6 步 → 3 步" in notice, notice
        assert "steer-out/04.txt" in detail, detail
    finally:
        _release(panel)


def test_the_shared_instruction_says_a_steer_rewrites_the_plan_and_voids_old_steps():
    """提示词那一半：转向 = 改写计划 + 旧步骤作废 + 说明替换。

    产品侧只能"发现没改写并说出来"（上一条），让模型真的去改写的那句话必须在这段
    共用指令里——它是两条引擎共用的唯一措辞源，不另抄一份到计划模式的说明里。
    """
    from pet.assistant import prompt as prompt_mod

    communication = prompt_mod.COMMUNICATION_CONTEXT
    assert "转向就改写计划" in communication, communication
    assert "作废或改写" in communication, communication
    assert "替换了哪几步" in communication, communication
    # 矩阵 R3 的另一半：旧计划已经产出的东西（那 6 个 `.txt`）也要一并撤掉。
    assert "已经产出的旧产物一并撤掉" in communication, communication
    system = prompt_mod.build_assistant_messages(user_text="改成只写清单前 3 个条目")[0]["content"]
    assert "转向就改写计划" in system, "这句必须真的进 system，不是死常量"


# ---------------------------------------------------------------- 判据本身（纯函数）
def test_the_plan_rewrite_verdict_speaks_only_about_step_texts():
    """判据只看"步骤文本序列变没变"：状态翻转不算改写（把旧步骤标完成，它们还在计划里）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    assert steer_plan_mod.step_texts(_Snapshot(SIX_TXT)) == SIX_TXT
    assert steer_plan_mod.step_texts(None) == ()

    rewritten = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), THREE_MD, wrote_plan=True)
    assert rewritten is not None and rewritten.kind == steer_plan_mod.REWRITTEN
    # 判据是**文本**：`.txt` 那六步在 `.md` 计划里一条都不在了，所以两侧都点名。
    assert rewritten.removed == SIX_TXT
    assert rewritten.added == THREE_MD
    assert "6 步 → 3 步" in rewritten.text, rewritten.text
    assert "不再在计划里" in rewritten.detail and "新进计划" in rewritten.detail
    # 可见那一行也点名（最多两步）+「等 N 步」，用户不悬停就看得见。

    unchanged = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), SIX_TXT, wrote_plan=True)
    assert unchanged is not None and unchanged.kind == steer_plan_mod.MISSING
    assert "已按转向改写" not in unchanged.text


def test_a_longer_plan_is_not_a_rewrite_unless_old_steps_actually_left():
    """计划**变长**不算改写：旧步骤一条不少地留着、新步骤追加在后面 → MISSING。

    这一格就是审查指出的假阳性本身（纯判据层，不经过 lane）：「两份序列不相等」曾等于
    「改写过」，于是"旧六步 + 新三步"被读成「已按转向改写」。真判据是"旧步骤里至少有
    一条真的不在新计划里了"——追加不改旧步骤，所以它必须落到没改写那一侧。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    appended = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), SIX_TXT + THREE_MD, wrote_plan=True)
    assert appended is not None, "有证据就得说话（不是沉默）"
    assert appended.kind == steer_plan_mod.MISSING, (
        "旧步骤原样保留、只追加新步骤，被读成了改写：" + appended.text)
    assert "已按转向改写" not in appended.text
    assert appended.removed == (), appended.removed
    assert appended.added == THREE_MD, appended.added
    assert "追加" in appended.text, appended.text


def test_a_partial_rewrite_names_exactly_the_steps_it_replaced():
    """只换掉其中几步时，点名的是**真被换掉的那几步**（不是整份计划）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    before = ("01 青杉港 → steer-out/01.txt", "02 白鹭桥 → steer-out/02.txt",
              "03 石榴坡 → steer-out/03.txt")
    after = (before[0], "02 白鹭桥 → steer-out/02.md", before[2])
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(before), after, wrote_plan=True)
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN
    assert verdict.removed == (before[1],), verdict.removed
    assert verdict.added == ("02 白鹭桥 → steer-out/02.md",), verdict.added
    assert before[0] not in verdict.detail, verdict.detail
    assert before[1] in verdict.detail, verdict.detail


def test_the_verdict_reads_the_real_projection_snapshot_not_a_test_double():
    """真实 `PlanSnapshot`（投影解析器的产物）走同一条路：替身骗不了这一格。

    计划快照的生产形态由 `harness_projection.parse_plan_snapshot` 给出（Rust
    `plan.update` 的输出字节）。这里用**真解析器**造两份快照，确认判据与措辞在真实对象上
    同样成立——否则用例只能证明"我自己的替身和我自己的判据对得上"。
    """
    import json

    from pet.assistant import harness_projection as projection_mod
    from pet.assistant import harness_steer_plan as steer_plan_mod

    def snapshot(*texts):
        payload = {"items": [{"id": f"step-{index}", "text": text, "status": "pending"}
                             for index, text in enumerate(texts, start=1)]}
        return projection_mod.parse_plan_snapshot(
            json.dumps(payload).encode("utf-8"), event_id="event:7", sequence=7)

    before = steer_plan_mod.step_texts(snapshot(*SIX_TXT))
    after = steer_plan_mod.step_texts(snapshot(*THREE_MD))
    assert before == SIX_TXT and after == THREE_MD
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(before), after, wrote_plan=True)
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN
    # 读不成的快照（投影给 `error`）= 没有可比对的证据，不当成"没有计划"。
    broken = projection_mod.parse_plan_snapshot(b"not json")
    assert steer_plan_mod.step_texts(broken) == ()
    assert steer_plan_mod.judge(
        steer_plan_mod.SteerMark(None), steer_plan_mod.step_texts(broken),
        wrote_plan=False) is None


def test_an_empty_plan_is_not_described_as_unchanged_old_steps():
    """一次计划都没写过：措辞不能是"旧步骤仍然有效"（那是另一档事实）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(()), (), wrote_plan=False)
    assert verdict is not None and verdict.kind == steer_plan_mod.MISSING
    assert "没有写过计划" in verdict.text, verdict.text
    assert "旧步骤仍然有效" not in verdict.text, verdict.text


@pytest.mark.parametrize("before, after", [
    (None, SIX_TXT),                       # 转向那一刻读不成
    (SIX_TXT, None),                       # 结束那一刻读不成
])
def test_no_evidence_is_never_an_accusation(before, after):
    """读不出来 = 没有可比对的证据：既不指控，也不给回执。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    verdict = steer_plan_mod.judge(
        None if before is None else steer_plan_mod.SteerMark(before),
        None if after is None else after,
        wrote_plan=False)
    assert verdict is None


def test_the_receipt_names_a_bounded_number_of_steps():
    """步骤多到一屏放不下时，点名有界 + 「等 N 步」，不把整份计划塞进一行提示。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    many = tuple(f"第 {index} 步" for index in range(1, 13))
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(many), (), wrote_plan=True)
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN
    assert len(verdict.removed) == len(many)
    assert len(verdict.detail.splitlines()) == 1, "回执的明细只占一行"
    assert f"等 {len(many) - steer_plan_mod.MAX_NAMED} 步" in verdict.detail


# ---------------------------------------------------------------- ⑤ 送达回执（Astra §4）
def _steer_returning(lane, receipt, *, text=STEER):
    """把替身的 `steer` 换成"引擎回执"：真 `HarnessTurn.steer` 返回的就是 `SubmitResult`。"""
    lane.turn.steer = lambda _text: types.SimpleNamespace(receipt=receipt)
    return _steer(lane.panel, lane, text)


def _receipt_rows(panel) -> list:
    """会话流里的**留痕行**（`StepBar(action_receipt=True)`）——不是消息、不是工具调用。"""
    from pet.assistant.cards import StepBar

    rows = []
    for index in range(panel.conversation_layout.count()):
        item = panel.conversation_layout.itemAt(index)
        widget = item.widget() if item is not None else None
        if isinstance(widget, StepBar) and getattr(widget, "_action_receipt", False):
            rows.append(widget)
    return rows


def test_a_receipt_without_delivery_status_keeps_the_old_semantics(tmp_path, monkeypatch):
    """老引擎/老回执（没有 `deliveryStatus`）→ 旧行为逐字不变：不抛、不多一格、不报成功。

    **这是规格，不是缺陷**（独立审查曾建议"缺字段就拒绝发送"，不采纳）：老引擎上因为
    缺字段就不发，等于把升级约束变成功能回退，比误报更糟。降级的落点是"照样插气泡、
    照样发出、一个字都不多说"——不宣称已送达，也不宣称没送到。

    判据只有一条：这一格**没报**（`legacy`），不是"报了 accepted"。所以屏上既
    不出现「已送达」（那是替引擎宣布成功），也不出现问题行（那是替引擎宣布失败）。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    legacy = steer_plan_mod.delivery_status({"turnId": "turn:1", "acceptedSequence": 3})
    assert legacy.status == steer_plan_mod.DELIVERY_LEGACY
    assert legacy.reported is False
    assert legacy.void is False and legacy.queued is False
    assert steer_plan_mod.delivery_text(legacy) == "", "老回执不该在屏上多编一格"
    assert steer_plan_mod.delivery_status(None).status == steer_plan_mod.DELIVERY_LEGACY
    assert steer_plan_mod.delivery_status("nonsense").status == steer_plan_mod.DELIVERY_LEGACY

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        bubbles = len(panel._bubbles)
        assert _steer_returning(lane, {}) is True, "没有这一格时按旧语义受理"
        assert len(panel._bubbles) == bubbles + 1, "插话气泡照旧"
        assert _receipt_rows(panel) == [], "老回执不该多出一行"
        assert problem_notice.PROBLEM_STEER_DELIVERY not in _problems(panel)
        assert lane._steer_mark is not None, "旧语义下照样要判计划改写"
    finally:
        _release(panel)


@pytest.mark.parametrize("status", ["accepted", "drained"])
def test_a_delivered_steer_says_so_on_the_receipt_row(tmp_path, monkeypatch, status):
    """`accepted` / `drained` → 一行「你的操作 · 插话已送达」，且不计工具调用。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    receipt = {"turnId": "turn:1",
               "deliveryStatus": {"status": status, "reason": ""}}
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer_returning(lane, receipt) is True
        rows = _receipt_rows(panel)
        assert len(rows) == 1, rows
        text = rows[0].text()
        assert "你的操作" in text and "已送达" in text, text
        assert rows[0].tool_call_count() == 0, "留痕不是工具调用"
        assert problem_notice.PROBLEM_STEER_DELIVERY not in _problems(panel)
        assert lane._steer_mark is not None
    finally:
        _release(panel)


def test_a_deferred_steer_says_it_is_still_queued(tmp_path, monkeypatch):
    """`deferred` → 屏上说**排队**（送达还没发生），不冒充已送达，也不挂问题行。

    **这是规格，不是缺陷**（独立审查曾把它读成"不该返回成功"，不采纳）：产品语义里
    `deferred` = 引擎已接收、排队待投递，用户按 `Ctrl+Enter` 要的就是"插队/排队"——
    所以照样上屏、照样算受理，只是不许说成"已送达"。排队的那一次在回合收尾时由
    `_settle_steer_deliveries` 落成已送达/未送达（见下面三条），不会永远停在排队。
    """

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    receipt = {"deliveryStatus": {"status": "deferred", "reason": "等当前步骤结束"}}
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer_returning(lane, receipt) is True
        rows = _receipt_rows(panel)
        assert len(rows) == 1, rows
        text = rows[0].text()
        assert "已排队" in text, text
        assert "已送达" not in text, "排队不许说成送达：" + text
        assert problem_notice.PROBLEM_STEER_DELIVERY not in _problems(panel), (
            "排队不是失败")
        assert lane._steer_mark is not None, "排队的那一次仍然算转向（终态要判改写）"
    finally:
        _release(panel)


def test_an_undelivered_steer_is_invalid_and_leaves_a_visible_trace(
        tmp_path, monkeypatch):
    """`undelivered` → 这一次操作**无效**：不留插话气泡、输入原样留着、留痕 + 常显问题行。

    证据是事件：引擎明说没送到，产品就不许把这句话画成"这一轮里的用户消息"（伪造），
    也不许把它当成一次转向去判计划改写。用户得看得见"未送达"并能直接重发。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    receipt = {"deliveryStatus": {"status": "undelivered", "reason": "回合已经结束"}}
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        bubbles = len(panel._bubbles)
        assert _steer_returning(lane, receipt) is False, "没送到不许返回成功"
        assert len(panel._bubbles) == bubbles, "没送到的那句话不许画成用户消息"
        assert panel.input_text().strip() == STEER, "输入原样留着，用户才能重发"
        assert lane._steer_mark is None, "没送到就不是一次转向，不许记基线"

        rows = _receipt_rows(panel)
        assert len(rows) == 1, rows
        text = rows[0].text()
        assert "未送达" in text and "回合已经结束" in text, text
        assert text.startswith("✗"), "未送达那一行要显眼（失败色），不许混在普通记录里"
        assert rows[0].tool_call_count() == 0

        notice = _problems(panel).get(problem_notice.PROBLEM_STEER_DELIVERY)
        assert notice, "未送达必须常显，不能只在会滚走的留痕里"
        assert "未送达" in notice[0] and "回合已经结束" in notice[0], notice

        lane.on_terminal(_terminal_view(lane))
        assert problem_notice.PROBLEM_PLAN_STEER not in _problems(panel), (
            "没送到就没有「计划被改写」这件事可判")
    finally:
        _release(panel)


def test_an_unreadable_delivery_status_is_not_reported_as_success(tmp_path, monkeypatch):
    """字段在、值读不懂 → 「无法确认」：既不说送达，也不说失败（不猜）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    delivery = steer_plan_mod.delivery_status({"deliveryStatus": "queued-ish"})
    assert delivery.status == steer_plan_mod.DELIVERY_UNKNOWN
    assert delivery.reported is True and delivery.void is False
    text = steer_plan_mod.delivery_text(delivery)
    assert "无法确认" in text and "已送达" not in text, text

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer_returning(lane, {"deliveryStatus": "queued-ish"}) is True
        rows = _receipt_rows(panel)
        assert rows and "无法确认" in rows[0].text(), [row.text() for row in rows]
        assert problem_notice.PROBLEM_STEER_DELIVERY in _problems(panel)
    finally:
        _release(panel)


# ---------------------------------------------------------------- ⑦ 排队（deferred）的终态对账
def _settled_view(lane, *codes, engine_codes=()):
    """终态视图 + 引擎在原因码里报的送达结论（Astra §4 的终态核对）。"""
    view = _terminal_view(lane)
    view.reason_codes = tuple(codes)
    view.harness_reason_codes = tuple({"code": code} for code in engine_codes)
    return view


@pytest.mark.parametrize("codes, engine_codes, expected, prominent", [
    ((), (), "未送达", True),
    (("steering_drained",), (), "已送达", False),
    ((), ("steering_undelivered",), "未送达", True),
])
def test_a_queued_steer_is_settled_at_terminal_and_never_left_saying_queued(
        tmp_path, monkeypatch, codes, engine_codes, expected, prominent):
    """排队不是落点：回合结束那一刻必须落成已送达/未送达，未送达要显眼。

    三档证据互不冒充（`harness_steer_plan.settle_queued`）：引擎报 drained → 已送达；
    报 undelivered → 未送达；两样都没有 → **未送达**（没拿到确认），并把这句话挂上
    常显问题行。修前那一行永远停在"已排队"，用户以为插进去了，其实可能没有。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    receipt = {"deliveryStatus": {"status": "deferred", "reason": "等当前步骤结束"}}
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer_returning(lane, receipt) is True
        rows = _receipt_rows(panel)
        assert len(rows) == 1 and "已排队" in rows[0].text(), [r.text() for r in rows]

        lane.on_terminal(_settled_view(lane, *codes, engine_codes=engine_codes))

        rows = _receipt_rows(panel)
        assert len(rows) == 1, "对账是**原地**换掉那一行，不许并排两条"
        text = rows[0].text()
        assert expected in text, text
        assert "已排队" not in text, "回合都结束了还挂着排队：" + text
        if prominent:
            notice = _problems(panel).get(problem_notice.PROBLEM_STEER_DELIVERY)
            assert notice, "未送达必须常显"
            assert "未送达" in notice[0], notice
        else:
            assert problem_notice.PROBLEM_STEER_DELIVERY not in _problems(panel)
    finally:
        _release(panel)


def test_a_leftover_queued_steer_is_settled_even_without_a_terminal(tmp_path, monkeypatch):
    """没等到终态就重发/换读：留下的"排队"这一拍落成"未送达"，不许跟着下一轮。

    同一条出口（`_settle_queued_steers`）在 `on_terminal` 与"新的一轮开始"两处调用；
    这里直接走这条出口，因为面板忙时按发送进的是**回合队列**（不是新的一轮），
    "新的一轮"那段路径在面板态里造不出来。没拿到终态 = 没拿到"进了请求"的确认。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    receipt = {"deliveryStatus": {"status": "deferred"}}
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer_returning(lane, receipt) is True
        assert "已排队" in _receipt_rows(panel)[0].text()

        lane._settle_queued_steers()          # 与"新的一轮开始"同一个出口

        rows = _receipt_rows(panel)
        assert len(rows) == 1, [r.text() for r in rows]
        assert "未送达" in rows[0].text(), rows[0].text()
        assert problem_notice.PROBLEM_STEER_DELIVERY in _problems(panel)
    finally:
        _release(panel)


def test_the_settlement_rule_reads_only_engine_codes():
    """对账只看引擎原因码：`settle_queued` 对非排队的一律不改判（不重复判一次）。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    queued = steer_plan_mod.Delivery(steer_plan_mod.DELIVERY_DEFERRED)
    settled = steer_plan_mod.settle_queued(queued, codes=("steering_drained",))
    assert settled.status == steer_plan_mod.DELIVERY_DRAINED
    assert steer_plan_mod.settle_queued(
        queued, codes=("steering_undelivered",)).void is True
    confirmed = steer_plan_mod.settle_queued(queued)
    assert confirmed.void is True and confirmed.reason == steer_plan_mod.UNCONFIRMED_REASON
    delivered = steer_plan_mod.Delivery(steer_plan_mod.DELIVERY_DRAINED)
    assert steer_plan_mod.settle_queued(delivered) is delivered


def test_the_delivery_receipt_rows_go_away_with_the_conversation(tmp_path, monkeypatch):
    """留痕行不是消息：换会话（`_clear_bubbles`）时与气泡同一拍被摘掉，不留在新会话里。"""
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    receipt = {"deliveryStatus": {"status": "accepted"}}
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert _steer_returning(lane, receipt) is True
        assert len(_receipt_rows(panel)) == 1

        panel._clear_bubbles()
        app.processEvents()
        assert _receipt_rows(panel) == [], "旧会话的留痕行不许留在新会话的消息流里"
    finally:
        _release(panel)


# ---------------------------------------------------------------- ⑧ 真实回执链（不替 `turn.steer` 打桩）
class _WireTransport:
    """`HarnessClient` 的替身 transport：写完就当场回一帧（不连任何进程）。"""

    kind = "fake"
    started = True

    def __init__(self) -> None:
        self.written: list = []
        self.respond = None

    def start(self) -> None:
        return None

    def read_available(self, size):
        return b""

    def close(self) -> None:
        return None

    def write(self, data) -> None:
        self.written.append(bytes(data))
        if self.respond is not None:
            frame = json.loads(bytes(data).decode("utf-8").strip().splitlines()[-1])
            self.respond(frame)

    def sent(self) -> dict:
        assert self.written, "一个字节都没写出去"
        return json.loads(self.written[-1].decode("utf-8").strip().splitlines()[-1])


_WIRE_PROFILE = "profile:local"
_HELLO = {
    "kind": "hello",
    "protocolVersion": "ipc/1",
    "minProtocolVersion": "ipc/1",
    "maxProtocolVersion": "ipc/1",
    "instanceId": "instance:steer",
    "instanceEpoch": 1,
    "profileId": _WIRE_PROFILE,
    "featuresAccepted": [],
    "featuresRejected": [],
    "limits": {},
}


def _wire_client(answer):
    """一个**真** `HarnessClient`（只有 transport 是替身）：回帧内容由 `answer` 决定。"""
    from pet.harness_client import client as client_mod

    transport = _WireTransport()

    def reply(frame: dict) -> None:
        payload = _HELLO if frame.get("method") == "hello" else answer
        if callable(payload):
            payload = payload(frame)
        pending = client._pending.get(str(frame["id"]))
        if pending is None:
            return
        if isinstance(payload, dict) and "error" in payload:
            from pet.harness_client.errors import rpc_error_from_payload

            pending.error = rpc_error_from_payload(dict(payload["error"]))
        else:
            pending.result = payload
        pending.event.set()

    transport.respond = reply
    client = client_mod.HarnessClient(
        transport, profile_id=_WIRE_PROFILE, heartbeat_interval=None)
    client.hello = client._handshake(expect_instance=None)
    transport.written.clear()
    return client, transport


@pytest.mark.parametrize("receipt", [
    {   # 线缆形态 A：对象 + camelCase
        "turnId": "turn:1",
        "deliveryStatus": {"status": "undelivered", "reason": "这一轮已经结束"},
        "planRevision": {"planId": "plan:1", "revision": 2, "baseRevision": 1,
                         "changed": True, "removedIds": ["2"], "replacedIds": ["2"]},
    },
    {   # 线缆形态 B：裸字符串 + snake_case
        "turnId": "turn:1",
        "deliveryStatus": "undelivered",
        "deliveryReason": "这一轮已经结束",
        "planRevision": {"plan_id": "plan:1", "revision": 2, "base_revision": 1,
                         "changed": True, "removed_ids": ["2"], "replaced_ids": ["2"]},
    },
])
def test_the_real_turn_and_client_carry_the_receipt_into_the_steering_decision(
        tmp_path, monkeypatch, receipt):
    """不打 `turn.steer` 的桩：真 `HarnessTurn.steer` → 真 `HarnessClient.submit` 的
    `SubmitResult.receipt` → lane 的判读。两种线缆形态都跑到。

    这一格守的是"字段真的从线上走到判定"：修前的用例把 `turn.steer` 整个替掉，回执是
    用例自己拼的对象，`SubmitResult` / `client.steer` / `HarnessTurn.steer` 三个环节
    谁丢字段都不会红。
    """
    from pet.assistant.harness_session import HarnessTurn
    from pet.harness_client import SessionIdentity

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    client, transport = _wire_client(
        {"kind": "submit", "receipt": receipt, "duplicateOf": None})
    identity = SessionIdentity(_WIRE_PROFILE, "backend:local-harness",
                               "session:wire", "branch:main")
    turn = types.SimpleNamespace(identity=identity, client=client,
                                 harness_turn_id="turn:1")
    turn.steer = types.MethodType(HarnessTurn.steer, turn)
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        lane.turn = turn          # 只有 transport 是替身，其余全是生产代码
        assert _steer(panel, lane) is False, "undelivered 不许返回成功"

        sent = transport.sent()
        assert sent["params"]["submission"]["payload"]["intentKind"] == "steering", (
            "插话走的必须是 `intentKind=steering` 的 session.submit")
        assert (sent["params"]["submission"]["payload"]["text"] == STEER)

        revision = lane.plan_revision()
        assert revision is not None, "回执里的 planRevision 没有走到 lane"
        assert (revision.plan_id, revision.revision, revision.base_revision) == (
            "plan:1", 2, 1)
        assert revision.removed_ids == ("2",) and revision.replaced_ids == ("2",)

        rows = _receipt_rows(panel)
        assert rows and "未送达" in rows[0].text(), [r.text() for r in rows]
        assert "这一轮已经结束" in rows[0].text(), rows[0].text()
        assert problem_notice.PROBLEM_STEER_DELIVERY in _problems(panel)
    finally:
        _release(panel)


# ---------------------------------------------------------------- ⑥ 计划版本（planRevision）
def test_an_old_plan_store_without_a_revision_reads_back_identically():
    """老 store / 老引擎：没有 `planRevision` 这一格 → 判据落回文本那条旧路径，一字不差。

    兼容迁移那一格（Astra §4）：老 plan 读成 revision 0；老回执里根本没有这一格时，
    `plan_revision()` 返回 ``None``——不拿"0"冒充"引擎说这是第 0 版"。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    assert steer_plan_mod.plan_revision({}) is None
    assert steer_plan_mod.plan_revision({"planRevision": None}) is None
    assert steer_plan_mod.plan_revision({"planRevision": "v3"}) is None
    # 报了计划、没报版本号：读成 0（老 plan 的那一格）。
    old = steer_plan_mod.plan_revision({"planRevision": {"planId": "plan:1"}})
    assert old is not None and old.revision == 0 and old.reported is True

    before, after = SIX_TXT, THREE_MD
    legacy = steer_plan_mod.judge(steer_plan_mod.SteerMark(before), after, wrote_plan=True)
    assert legacy is not None and legacy.kind == steer_plan_mod.REWRITTEN
    assert "6 步 → 3 步" in legacy.text
    assert "计划 rev" not in legacy.detail, "没报版本时明细里不许编一个版本号"


def test_plan_revision_diff_decides_the_rewrite_instead_of_the_text_comparison():
    """证据是事件：`planRevision.removed_ids/replaced_ids` 压过文本比较。

    两格都钉住：
    * 文本**看起来一样**、引擎说 `removedIds` 里有第 2 步 → 仍然是被作废/替换（回执点名）；
    * 文本**看起来不一样**（6 步 → 3 步）、引擎说 `changed: false` → 没有改写，
      绝不许因为"两份文本不相等"就报改写。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    steps = ("01 青杉港 → out/01.txt", "02 白鹭桥 → out/02.txt",
             "03 石榴坡 → out/03.txt")
    ids = ("1", "2", "3")
    revision = steer_plan_mod.PlanRevision(
        plan_id="plan:7", revision=2, base_revision=1, changed=True,
        removed_ids=("2",), replaced_ids=("2",))
    same_texts = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(steps, ids), steps, wrote_plan=True, revision=revision)
    assert same_texts is not None and same_texts.kind == steer_plan_mod.REWRITTEN
    assert same_texts.removed == (steps[1],), same_texts.removed
    assert "out/02.txt" in same_texts.detail, same_texts.detail
    assert "计划 rev 2（基于 rev 1）" in same_texts.detail, same_texts.detail

    unchanged = steer_plan_mod.PlanRevision(plan_id="plan:7", revision=3,
                                            base_revision=2, changed=False)
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), THREE_MD, wrote_plan=True, revision=unchanged)
    assert verdict is not None and verdict.kind == steer_plan_mod.MISSING, (
        "引擎说没变，文本却不等——不许据此报改写")
    assert "已按转向改写" not in verdict.text, verdict.text
    assert "引擎判定这份计划没有变" in verdict.detail, verdict.detail

    # 只报了 `changed: false`（没有 plan id / 版本号）也照样算证据：不用等一整套字段。
    only_flag = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT), THREE_MD, wrote_plan=True,
        revision=steer_plan_mod.plan_revision({"planRevision": {"changed": False}}))
    assert only_flag is not None and only_flag.kind == steer_plan_mod.MISSING


def test_a_revision_that_predates_the_steer_does_not_veto_the_text_evidence():
    """转向那一刻就已经知道的版本，不能拿它的 `changed: false` 去否决文本证据。

    引擎在回执上可以同时报"当前计划是 rev 2"，而 rev 2 是转向**之前**产生的那一版；
    用它去说"计划没有变"会把这一轮真的改写读成没改写。界线是 `SteerMark.revision`：
    只有**比它新**的那一版才算这一轮变化的证据；正证据（被拿掉的 id）与新旧无关。
    """
    from pet.assistant import harness_steer_plan as steer_plan_mod

    stale = steer_plan_mod.PlanRevision(plan_id="plan:1", revision=2,
                                        base_revision=1, changed=False)
    assert steer_plan_mod.revision_since(stale, 2).changed is None, (
        "不比转向时新的一版不许当这一轮的证据")
    assert steer_plan_mod.revision_since(stale, 1).changed is False, (
        "转向之后才产生的那一版才算数")
    verdict = steer_plan_mod.judge(
        steer_plan_mod.SteerMark(SIX_TXT, revision=2), THREE_MD, wrote_plan=True,
        revision=steer_plan_mod.revision_since(stale, 2))
    assert verdict is not None and verdict.kind == steer_plan_mod.REWRITTEN

    stale_ids = steer_plan_mod.PlanRevision(
        plan_id="plan:1", revision=2, changed=False, removed_ids=("3",))
    mark = steer_plan_mod.SteerMark(("a 步", "b 步", "c 步"), ("1", "2", "3"),
                                    revision=2)
    named = steer_plan_mod.judge(
        mark, mark.steps, wrote_plan=True,
        revision=steer_plan_mod.revision_since(stale_ids, 2))
    assert named is not None and named.kind == steer_plan_mod.REWRITTEN
    assert named.removed == ("c 步",), named.removed


def test_a_new_session_never_inherits_the_previous_plan_revision(tmp_path, monkeypatch):
    """换会话：上一条会话的 revision 不许出现在新会话的「当前进度」里（不张冠李戴）。

    审查标的这一格是"归属只在新值到达时才更新"：新会话还没收到 `planRevision` 时，
    旧的归属仍挂着——读侧必须按**当前会话**核，核不上就显示没有版本（0），不是显示
    别人的版本。
    """
    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    lane._plan_snapshot_checked = lambda: (_real_snapshot(*SIX_TXT), "")
    try:
        first = panel._current_session_id()
        _send(panel, lane, text="给每个条目写一个 .txt")
        lane.note_plan_revision({"planRevision": {"planId": "plan:1", "revision": 3}})
        assert lane.plan_revision().revision == 3
        lane.on_terminal(_terminal_view(lane))

        panel.new_session()
        assert panel._current_session_id() != first
        assert lane.plan_revision() is None, "新会话读到了上一条会话的计划版本"

        panel._refresh_todo_view()
        assert panel.todo_view.revision() == 0
        assert "计划 rev" not in panel.todo_view.header.toolTip(), (
            panel.todo_view.header.toolTip())

        # 新会话自己拿到回执之后，那个版本才是它的。
        lane.note_plan_revision({"planRevision": {"planId": "plan:2", "revision": 1}})
        assert lane.plan_revision().plan_id == "plan:2"
    finally:
        _release(panel)


def test_plan_revision_moves_forward_and_is_shown_in_the_progress_panel(tmp_path, monkeypatch):
    """版本只前进不后退（乱序回执），面板「当前进度」读的是这一版——计数仍是条目本身。"""
    from pet.assistant import harness_steer_plan as steer_plan_mod

    monkeypatch.setenv("PET_HARNESS_BIN", str(tmp_path / "no-harness.exe"))
    panel, lane, _fake, _workspace = _panel(tmp_path)
    lane._plan_snapshot_checked = lambda: (_real_snapshot(*SIX_TXT), "")
    try:
        _send(panel, lane, text="给每个条目写一个 .txt")
        assert lane.plan_revision() is None, "引擎没报过版本时不给一个假版本号"
        lane.note_plan_revision({"planRevision": {"planId": "plan:1", "revision": 1}})
        assert lane.plan_revision().revision == 1
        lane.note_plan_revision(
            {"planRevision": {"planId": "plan:1", "revision": 2, "baseRevision": 1}})
        assert lane.plan_revision().revision == 2
        # 乱序回执（迟到的 rev 1）不许把版本号读回退。
        lane.note_plan_revision({"planRevision": {"planId": "plan:1", "revision": 1}})
        assert lane.plan_revision().revision == 2

        panel._refresh_todo_view()
        view = panel.todo_view
        assert view.revision() == 2, view.revision()
        assert "计划 rev 2" in view.header.toolTip(), view.header.toolTip()
        assert view.progress_text() == "完成 0/6", (
            "版本不冒充进度：完成数只能来自计划条目本身")

        # 换一份计划（id 不同）就承认新的那一份：那不是回退，是另一份计划。
        lane.note_plan_revision(
            {"planRevision": {"planId": "plan:2", "revision": 1, "baseRevision": 0}})
        assert lane.plan_revision().plan_id == "plan:2"
        assert lane.plan_revision().revision == 1

        # 老回执（没有这一格）不改任何东西。
        lane.note_plan_revision({})
        assert lane.plan_revision().plan_id == "plan:2"
        assert steer_plan_mod.newer_revision(None, None) is None
    finally:
        _release(panel)

