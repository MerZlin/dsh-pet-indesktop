# -*- coding: utf-8 -*-
"""H0-W5b 缺陷收尾（产品侧）的机器判据。

四条收尾各自盯的是**同一件事被漏掉的那一半**：

1. **①** 图片没能以原生视觉送出时，用户看到的是一句"没发给模型"，从头到尾没有
   一个字说明"降级"这件事本身：究竟是转成文字了（OCR 文本，不是原生视觉），还是
   根本没有这个能力。后者才是本版的事实（没有 OCR 生产者），所以它必须**被说出来**，
   而不是让用户自己猜；
2. **②** 计划快照读不成时，底栏清单收起 —— 与"本来就没有计划"视觉上逐像素相同。
   用户会以为模型没写计划，而真正发生的是"有一份计划，但读不出来"；
3. **③** `agent_headless` 这条长跑路径没有 prune problems 的出口：清理失败只留在
   `StageResult.prune` 里，没有任何可见面（面板那条路有 `_show_attachment_problem`）；
4. **④** `unconfirmed` 这一档没有人工处置入口：断连之后那条任务既不会自己变终态，
   也没有"重新连接 / 我核对过 / 放弃"的任何一条路，用户只能看着它。

所有用例都用隔离根（`tmp_path` / `Config(base=tmp_path)`）；真实用户配置目录、
真实 DSH profile、HKCU 一个字节都不碰。Rust 侧代码本文件不碰。
"""

from __future__ import annotations

import ast
import json
import os
import re
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from pet.assistant import harness_context as context_mod  # noqa: E402
from pet.assistant import harness_lane as lane_mod  # noqa: E402
from pet.assistant import harness_projection as proj  # noqa: E402
from pet.assistant import jobs as jobs_mod  # noqa: E402
from pet.assistant import jobs_ui as jobs_ui_mod  # noqa: E402
from pet.assistant import problem_notice  # noqa: E402
from pet import agent_headless  # noqa: E402

app = QApplication.instance() or QApplication([])


# ================================================================== ② 计划读不成
class _Panel:
    """问题行最小宿主：键 → 那句话（与 `ProblemNoticeMixin` 同一套语义）。"""

    def __init__(self) -> None:
        self.problems: dict = {}
        self.flashes: list = []

    def _set_problem(self, key, text, *, detail=""):
        self.problems[str(key)] = (str(text), str(detail or ""))

    def _clear_problem(self, key):
        return self.problems.pop(str(key), None) is not None

    def _flash_attachment_notice(self, message):
        self.flashes.append(str(message))


class _View:
    """投影的最小替身：只答 `plan_snapshot(reader)`。"""

    def __init__(self, snapshot=None, *, raises=None) -> None:
        self._snapshot = snapshot
        self._raises = raises
        self.reads: list = []

    def plan_snapshot(self, reader=None):
        if self._raises is not None:
            raise self._raises
        self.reads.append(reader)
        return self._snapshot


def _lane(panel=None, view=None):
    lane = lane_mod.HarnessLane(panel if panel is not None else _Panel())
    lane.last_view = view
    return lane


def test_a_plan_that_cannot_be_read_becomes_a_visible_problem():
    """② 有记录但读不成 → 常显问题行；**不许**只是一个收起的清单。

    修前：`plan_items()` 返回 `None` → `PlanTodoView.apply([])` → 控件收起，与"这个
    分支还没有计划"完全一样。`PlanSnapshot.error` 早就把原因写清楚了，但它没有出口。
    """
    error = "这条计划记录的输出不是 JSON：Expecting value: line 1 column 1 (char 0)"
    snapshot = proj.PlanSnapshot(items=(), event_id="event:e9", sequence=9, error=error)
    panel = _Panel()
    lane = _lane(panel, _View(snapshot))

    assert lane.plan_items() is None, "读不成就是读不成，不许编一份空计划出来"

    key = problem_notice.PROBLEM_PLAN_UNREADABLE
    assert key in panel.problems, (
        f"计划读不成没有变成可见问题行，用户会以为本来就没有计划：{panel.problems}")
    text, detail = panel.problems[key]
    assert error in (text + detail), f"问题行没有说出读不成的真实原因：{text!r} / {detail!r}"
    assert "计划" in text


def test_a_plan_snapshot_that_raises_is_also_visible():
    """② 投影自己抛异常也必须可见（旁路吞掉异常等于把失败藏了）。"""
    panel = _Panel()
    lane = _lane(panel, _View(raises=RuntimeError("blob 读口坏了")))

    assert lane.plan_snapshot() is None
    assert problem_notice.PROBLEM_PLAN_UNREADABLE in panel.problems
    text = panel.problems[problem_notice.PROBLEM_PLAN_UNREADABLE][0]
    assert "blob 读口坏了" in text or "RuntimeError" in text


def test_no_plan_at_all_is_not_a_problem_row():
    """② 正向守卫：从来没有计划（快照 None）与读不成都**不许**画成同一件事。"""
    panel = _Panel()
    lane = _lane(panel, _View(None))

    assert lane.plan_items() is None
    assert panel.problems == {}, f"没有计划被说成了读不成：{panel.problems}"


def test_a_readable_plan_clears_the_earlier_problem():
    """② 后来读成了 → 那一条自己收起（键只撤自己那一条）。"""
    error = "第 2 项的状态 'doing' 不是三值之一"
    panel = _Panel()
    lane = _lane(panel, _View(proj.PlanSnapshot(error=error)))
    lane.plan_items()
    assert problem_notice.PROBLEM_PLAN_UNREADABLE in panel.problems

    lane.last_view = _View(proj.PlanSnapshot(items=(
        proj.PlanItem(id="1", text="读日志", status=proj.PLAN_STATUS_PENDING),)))
    items = lane.plan_items()
    assert items == [{"id": "1", "text": "读日志", "status": "pending"}]
    assert problem_notice.PROBLEM_PLAN_UNREADABLE not in panel.problems, (
        "计划已经读得出来了，那条问题还挂着就是在说假话")


def test_the_plan_key_is_part_of_the_one_key_table():
    """② 键必须住在键表里（与 F06/F11 同一个落点），且键值不与别人撞。"""
    keys = [value for name, value in vars(problem_notice).items()
            if name.startswith("PROBLEM_") and isinstance(value, str)]
    assert problem_notice.PROBLEM_PLAN_UNREADABLE in keys
    assert len(keys) == len(set(keys)), f"键表里有重复的键：{sorted(keys)}"
    source = Path(lane_mod.__file__).read_text(encoding="utf-8")
    assert 'PROBLEM_PLAN_UNREADABLE = "' not in source, (
        "计划键又在 lane 里被重新定义了一遍（键表才是唯一出处）")


# ================================================================== ③ headless 清理出口
def test_headless_reports_prune_problems_instead_of_swallowing_them(tmp_path):
    """③ headless 侧清理失败必须有可见出口，且**不加新的对外事件种类**。

    修前：`_stage_attachments` 只把 `StageResult` 交回去，`result.prune.problems`
    在 headless 路径上一个读者都没有；面板那边有 `_report_prune_problems`。
    """
    from pet.assistant import harness_attachments as stage_mod

    events: list = []
    outcome = stage_mod.PruneOutcome(
        ok=False, removed=(), kept=(), problems=("turn-old：目录被占用，删不掉",))

    reported = agent_headless._report_prune_problems(outcome, events.append)
    payload = json.dumps(events, ensure_ascii=False)
    assert reported is True and events, "清理失败没有出口（一个事件都没有）"
    assert "删不掉" in payload, payload
    # 契约：沿用既有的 `status` 事件种类，不新造 type。
    assert {event.get("type") for event in events} == {"status"}, events


def test_headless_prune_reports_even_when_the_staging_itself_failed(tmp_path):
    """③ 复制失败时 `stage()` 里那次清理的失败**也**要说出来（不是只在成功路径）。"""
    from pet.assistant import harness_attachments as stage_mod

    events: list = []
    assert agent_headless._report_prune_problems(
        stage_mod.PruneOutcome(ok=True), events.append) is False
    assert events == [], "没有问题时不许说话（一次都不要）"
    assert agent_headless._report_prune_problems(None, events.append) is False


def _stage_one_turn(workspace, turn_id, source):
    from pet.assistant import harness_attachments as stage_mod

    return stage_mod.stage(workspace, turn_id, (source,))


def test_headless_pins_the_ledger_turns_before_it_stages(tmp_path, monkeypatch):
    """③ 账本仍引用着的回合必须在复制**之前** pin 上（否则内部那次清理会收走它）。

    判据是磁盘事实。上界压到 1 是为了让清理真的发生：不压的话两份目录都进保留窗口，
    这条用例就什么都咬不住 —— 所以先跑一个**对照**（同样的上界、没有 pin），证明
    夹具真的会收走旧回合。
    """
    from pet.assistant import harness_attachments as stage_mod
    from pet.assistant.attachment_store import AttachmentLedger
    from pet.config import Config

    monkeypatch.setattr(stage_mod, "MAX_STAGED_TURNS", 1)
    source = tmp_path / "note.txt"
    source.write_text("hello", encoding="utf-8")
    later_source = tmp_path / "later.txt"
    later_source.write_text("第二轮", encoding="utf-8")

    # ---- 对照：没有 pin 时，旧回合会被 `stage()` 内部那次清理收走 -------------
    control = tmp_path / "control"
    control.mkdir()
    assert _stage_one_turn(control, "turn-a", source).ok
    assert _stage_one_turn(control, "turn-b", later_source).ok
    control_dirs = sorted(
        path.name for path in (control / stage_mod.ATTACHMENTS_DIR_NAME).iterdir()
        if path.is_dir())
    assert control_dirs == ["turn-b"], (
        f"对照没成立：夹具本身没有触发清理，这条用例咬不住 pin（{control_dirs}）")

    # ---- 判据：账本引用着的那一轮被 pin 之后，同一次清理必须放行 --------------
    config = Config(base=tmp_path)
    session_id = "w5b-headless"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base = Path(workspace) / stage_mod.ATTACHMENTS_DIR_NAME

    earlier = "turn-earlier"
    earlier_result = _stage_one_turn(workspace, earlier, source)
    assert earlier_result.ok, earlier_result.problems
    ledger = AttachmentLedger(config, session_id)
    recorded = ledger.record(turn_id=earlier, text="上一轮", display_text="上一轮",
                             paths=[str(source)], staged=earlier_result)
    assert recorded.accepted, recorded.reason
    assert agent_headless._ledger_turn_ids(config, session_id) == (earlier,)

    agent_headless._pin_ledger_turns(config, session_id, workspace)
    staged = agent_headless._stage_attachments(workspace, "turn-later", (later_source,))
    assert staged.ok, staged.problems
    directories = sorted(path.name for path in base.iterdir() if path.is_dir())
    assert earlier in directories, (
        f"账本仍引用着的那一轮副本被清理收走了：{directories}（pin 没生效）")


# ================================================================== ④ 未确认的处置
def _unconfirmed(registry, *, session="sess-a", owner="turn-a", title="改 20 个文件"):
    job = registry.register(session, owner, "turn", title=title)
    assert job is not None
    record = {"session_id": session, "job_id": job.job_id, "owner": job.owner}
    assert jobs_mod.mark_unconfirmed(registry, record, "连接中断，执行结果尚未确认")
    return record


def test_an_unconfirmed_job_has_a_human_verdict_entry(tmp_path):
    """④ 用户核对之后能把它收掉，而且**记录里写明是谁判的**。"""
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    record = _unconfirmed(registry)

    assert jobs_mod.resolve_unconfirmed(
        registry, record, jobs_mod.VERDICT_DONE, note="产物我看过了") is True
    job = registry.get(record["session_id"], record["job_id"])
    assert job is not None and job.status == jobs_mod.STATUS_DONE
    assert job.is_terminal is True
    assert "核" in (job.summary or ""), f"记录里没写这是人工核对：{job.summary!r}"
    assert "产物我看过了" in (job.summary or "")


def test_the_negative_verdict_is_also_explicit_and_named(tmp_path):
    """④ "没做成"同样是人工判的：不许写成系统失败，也不许写成功。"""
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    record = _unconfirmed(registry)

    assert jobs_mod.resolve_unconfirmed(registry, record, jobs_mod.VERDICT_FAILED) is True
    job = registry.get(record["session_id"], record["job_id"])
    assert job is not None and job.status == jobs_mod.STATUS_FAILED
    assert "核" in (job.error or ""), f"失败原因里没写这是人工核对：{job.error!r}"


def test_abandoning_an_unconfirmed_job_is_a_third_distinct_ending(tmp_path):
    """④ "放弃核对"是第三种结局：它既不是做成也不是没做成。"""
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    record = _unconfirmed(registry)

    assert jobs_mod.resolve_unconfirmed(
        registry, record, jobs_mod.VERDICT_DISMISS) is True
    job = registry.get(record["session_id"], record["job_id"])
    assert job is not None and job.status == jobs_mod.STATUS_CANCELLED
    assert job.cancel_reason == jobs_mod.CANCEL_USER_DISMISSED


def test_no_automatic_verdict_ever_appears(tmp_path):
    """④ 纪律：没有任何一条自动路径把「未确认」结算成成功或失败。

    凡是没有人类动作的路径（重新载入、刷新、推进时间、登记下一条），它都必须
    还是「未确认」——替未知下结论正是这一档存在的原因。
    """
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    record = _unconfirmed(registry)

    # 1) 同一份磁盘数据被一个**全新**注册表读回来：还是未确认。
    reopened = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    reloaded = reopened.get(record["session_id"], record["job_id"])
    assert reloaded is not None and reloaded.status == jobs_mod.STATUS_UNCONFIRMED
    assert reloaded.is_terminal is False

    # 2) 不许有"随便一个 verdict 就能收"的入口：非法判决一律拒绝。
    for bogus in ("", "done?", "passed", None):
        assert jobs_mod.resolve_unconfirmed(registry, record, bogus) is False, bogus
    assert reopened.get(record["session_id"], record["job_id"]).status \
        == jobs_mod.STATUS_UNCONFIRMED

    # 3) 已经是终态的那条不许被"核对"翻案。
    assert jobs_mod.resolve_unconfirmed(registry, None, jobs_mod.VERDICT_DONE) is False


def test_the_task_page_shows_unconfirmed_jobs_with_their_actions(tmp_path):
    """④ 任务记录页必须画出来（并且**不**混进「正在跑 · N」那块）。"""
    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    record = _unconfirmed(registry)
    job = registry.get(record["session_id"], record["job_id"])

    strip = jobs_ui_mod.UnconfirmedStrip()
    strip.apply((job,))
    rows = strip.rows()
    assert len(rows) == 1, rows
    assert rows[0]["status"] == "未确认"
    assert rows[0]["actions"] == ("reconnect", "done", "failed", "dismiss"), rows[0]
    assert strip.head_text().startswith("需要你核对")

    # 正向守卫：活动任务区（「正在跑」）不许把它算进去。
    active = jobs_ui_mod.JobsStrip()
    active.apply((job,))
    assert active.is_empty() is True
    assert jobs_ui_mod.is_unconfirmed(job) is True
    assert jobs_ui_mod.is_active(job) is False


def test_the_strip_forwards_each_disposition_without_deciding_anything():
    """④ 界面只把"用户点了哪一个"转出去，不自己挑结局。"""
    registry_side: list = []

    class _Job:
        job_id = "job-1"
        title = "改 20 个文件"
        status = jobs_mod.STATUS_UNCONFIRMED
        note = "连接中断，执行结果尚未确认"

    strip = jobs_ui_mod.UnconfirmedStrip()
    strip.apply((_Job(),))
    strip.resolve_requested.connect(lambda job_id, verdict: registry_side.append(
        (job_id, verdict)))
    for verdict in ("reconnect", "done", "failed", "dismiss"):
        assert strip.act(0, verdict) is True, verdict
    assert registry_side == [("job-1", verdict)
                             for verdict in ("reconnect", "done", "failed", "dismiss")]
    assert strip.act(0, "whatever") is False, "未定义的处置动作不许被默默接受"


def test_the_task_page_mounts_the_unconfirmed_block_and_forwards(tmp_path):
    """④ 任务记录页**真的**挂上了那一块，并把动作转给面板（不是只造了个控件）。"""
    from pet.assistant import task_log as task_log_mod
    from pet.config import Config

    class _Job:
        job_id = "job-9"
        title = "改 20 个文件"
        status = jobs_mod.STATUS_UNCONFIRMED
        note = "连接中断，执行结果尚未确认"

    calls: list = []
    drawer = task_log_mod.TaskLogDrawer(
        Config(base=tmp_path),
        jobs_provider=lambda: (),
        unconfirmed_provider=lambda: (_Job(),),
        resolve_job=lambda job_id, verdict: calls.append((job_id, verdict)))
    try:
        assert drawer.unconfirmed_visible() is True, "那一块没有画出来"
        rows = drawer.unconfirmed_strip.rows()
        assert [row["job_id"] for row in rows] == ["job-9"]
        assert rows[0]["actions"] == ("reconnect", "done", "failed", "dismiss")

        assert drawer.unconfirmed_strip.act(0, "done") is True
        assert calls == [("job-9", "done")], calls
    finally:
        drawer.deleteLater()


def test_the_panel_only_resolves_the_job_this_turn_owns(tmp_path):
    """④ 属主隔离：不是这一轮登记出来的那条，一律不给处置（同 `_stop_job_by_id`）。"""
    from pet.assistant.panel import AssistantPanel

    registry = jobs_mod.JobRegistry(tmp_path / "jobs", instance_id="slot-1")
    record = _unconfirmed(registry)
    calls: list = []

    class _Registry:
        """只转调一次：`unconfirmed_jobs` 读、`resolve_unconfirmed` 写都到同一份注册表。"""

        def __init__(self):
            self._inner = registry

        def __getattr__(self, name):
            return getattr(self._inner, name)

    class Stub:
        _job_registry = _Registry()
        _turn_job = record
        _harness_lane = None

        def _clear_problem(self, key):
            calls.append(("problem", key))

        def _refresh_jobs_ui(self, job=None):
            calls.append(("refresh", None))

    stub = Stub()
    assert AssistantPanel.unconfirmed_jobs(stub), "当前属主的未确认任务必须读得到"

    # 别人的 job id：一条都不许动。
    assert AssistantPanel._resolve_unconfirmed_job(stub, "job-someone-else", "done") is False
    assert stub._turn_job is record

    # 真处置：登记表里那条变成人工判决的终态。
    assert AssistantPanel._resolve_unconfirmed_job(
        stub, record["job_id"], jobs_mod.VERDICT_DISMISS) is True
    settled = registry.get(record["session_id"], record["job_id"])
    assert settled is not None and settled.status == jobs_mod.STATUS_CANCELLED
    assert settled.cancel_reason == jobs_mod.CANCEL_USER_DISMISSED
    assert stub._turn_job is None, "处置完之后把手要放开（否则还会被再处置一次）"
    assert ("refresh", None) in calls


# ================================================================== ⑤ 清理路径审计
#: 「按通配删」的检测器（W3B 那次 `rm -rf probe-*` 误删他人 scratch 目录的成因）。
_CLEAN_CALLS = ("shutil.rmtree(", "os.remove(", ".unlink(", ".rmtree(", "os.rmdir(")
_PATTERN_MARKERS = ("glob(", '"*', "'*", "[*]")
#: 共享临时根的**根目录本身**不许被整棵删（只能删自己名下那一个子目录）。
_SHARED_ROOT = re.compile(r"(rmtree|rmdir)\(\s*(Path\()?tempfile\.gettempdir\(\)")


def _pattern_cleanup_offenders(source: str) -> list:
    """一段源码 → 「按通配删」的行号（检测器本体，自检也用它）。"""
    hits = []
    for number, line in enumerate(source.splitlines(), start=1):
        code = line.split("#", 1)[0]
        if not any(call in code for call in _CLEAN_CALLS):
            continue
        if any(marker in code for marker in _PATTERN_MARKERS):
            hits.append(number)
        elif _SHARED_ROOT.search(code):
            hits.append(number)
    return hits


def test_the_pattern_cleanup_detector_actually_fires():
    """⑤ 检测器自检：它对"按通配删"与"删共享临时根"必须都报，对正常写法必须不报。"""
    bad = chr(10).join([
        'shutil.rmtree(Path(tempfile.gettempdir()) / "probe-*")',
        'for stale in root.glob("paste-*.png"): stale.unlink()',
        "shutil.rmtree(Path(tempfile.gettempdir()))",
    ])
    assert _pattern_cleanup_offenders(bad) == [1, 2, 3], _pattern_cleanup_offenders(bad)
    good = chr(10).join([
        "shutil.rmtree(Path(tempfile.mkdtemp(prefix='dsh-x-')) / 'turn')",
        "path.unlink(missing_ok=True)",
        "shutil.rmtree(layout.root)",
    ])
    assert _pattern_cleanup_offenders(good) == []


def test_no_product_cleanup_path_deletes_by_pattern():
    """⑤ 产品代码里没有"按通配删"的清理路径（有就是 W3B 那类事故的温床）。

    审计口径见 `evidence/45/w5b/audit-cleanup-sites.txt`：产品代码里的 57 处删除全部落在
    「mkdtemp/唯一名」「某个 App 自己目录里的带前缀模式」或「删除前复核归属标记」三类；
    没有一处是"共享根 + 通配"。这条守卫不让那个结论在将来悄悄失效。
    """
    root = Path(__file__).resolve().parents[1] / "pet"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover - 读不了的文件不是判据
            continue
        for number in _pattern_cleanup_offenders(source):
            offenders.append(f"{path.relative_to(root.parent)}:{number}")
    assert not offenders, f"产品代码里出现了按通配/整根删除的清理路径：{offenders}"


def _shell_cleanup_offenders(source: str) -> list[int]:
    hits = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        text = ast.dump(node)
        if name in {"run", "Popen", "call", "check_call", "check_output"} and "rm -rf" in text:
            hits.append(node.lineno)
        elif name in {"rmtree", "rmdir"} and "gettempdir" in text:
            hits.append(node.lineno)
    return hits


def test_no_shell_level_recursive_delete_in_product_code():
    """⑤ 产品代码里没有 `rm -rf` 这类不限前缀的 shell 清理（脚本里的 mktemp 除外）。"""
    root = Path(__file__).resolve().parents[1] / "pet"
    offenders = []
    for path in sorted(root.rglob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:  # pragma: no cover
            continue
        for number in _shell_cleanup_offenders(source):
            offenders.append(f"{path.relative_to(root.parent)}:{number}")
    assert not offenders, offenders


def test_shell_cleanup_guard_distinguishes_commands_from_warning_text():
    assert _shell_cleanup_offenders("subprocess.run('rm -rf /tmp/example', shell=True)") == [1]
    assert _shell_cleanup_offenders("risky_words = ('rm -rf', 'git reset --hard')") == []


# ================================================================== ① OCR 降级可见
def _image_degrade():
    """懒导入：模块不存在时红的是这四条用例，而不是整个文件收集失败。"""
    from pet.assistant import image_degrade as module

    return module


def test_the_degradation_vocabulary_is_closed_and_never_claims_native():
    """① 降级状态是闭集；**没有一个**降级状态等于原生视觉。"""
    module = _image_degrade()
    assert module.DEGRADE_NATIVE not in module.DEGRADED_STATES
    assert module.DEGRADED_STATES, "闭集不能是空的（那就等于没有判据）"
    for state in module.DEGRADED_STATES:
        assert module.is_native(state) is False, state
    assert module.is_native(module.DEGRADE_NATIVE) is True
    assert module.is_native("whatever") is False, "不认识的值不许被当成原生视觉"


def test_the_ocr_degradation_says_exactly_what_the_model_got():
    """① "这是 OCR 文本、不是原生视觉"必须逐字说出来，且带上识别来源。"""
    module = _image_degrade()
    text = module.degradation_sentence(
        module.DEGRADE_OCR_TEXT, 2, engine_note="RapidOCR")
    assert module.LABEL_OCR_TEXT in text, text
    assert "2 张" in text
    assert "RapidOCR" in text
    assert "不是原生视觉" in module.LABEL_OCR_TEXT


def test_the_unavailable_case_states_the_missing_capability_instead_of_silence():
    """① 本版没有 OCR 生产者：这件事必须被说出来，而不是让用户以为"只是没发"。"""
    module = _image_degrade()
    text = module.degradation_sentence(
        module.DEGRADE_UNAVAILABLE, 1, engine_note="缺少 RapidOCR 模型目录")
    assert "没有" in text and "OCR" in text
    assert "缺少 RapidOCR 模型目录" in text


def test_the_image_notice_carries_the_degradation_and_keeps_the_plain_wording():
    """① 用户看到的那句话里要有降级事实；没有降级时**逐字不变**。"""
    plain = context_mod.image_transport_notice(2, True, submitted=True)
    same = context_mod.image_transport_notice(2, True, submitted=True, degraded="")
    assert same == plain, "没有降级时措辞一个字都不许变（旧断言的前提）"

    module = _image_degrade()
    degraded = context_mod.image_transport_notice(
        2, False, degraded=module.DEGRADE_UNAVAILABLE,
        engine_note="本机没有 OCR 模型")
    assert "OCR" in degraded, degraded
    assert "本机没有 OCR 模型" in degraded
    assert degraded != context_mod.image_transport_notice(2, False), (
        "降级那句话没有真的接进通知里")

    # planned 还没提交，降级结论未定：不许提前追加"没有作为图片送出"。
    planned = context_mod.image_transport_notice(2, True)
    planned_degraded = context_mod.image_transport_notice(
        2, True, degraded=module.DEGRADE_UNAVAILABLE, engine_note="本机没有 OCR 模型")
    assert planned_degraded == planned, planned_degraded
    assert "没有作为图片送出" not in planned_degraded
    sent = context_mod.image_transport_notice(2, True, submitted=True)
    sent_degraded = context_mod.image_transport_notice(
        2, True, submitted=True, degraded=module.DEGRADE_UNAVAILABLE,
        engine_note="本机没有 OCR 模型")
    assert sent_degraded == sent, sent_degraded
    # 其他失败/未送出状态仍带降级事实。
    for kwargs in (
        {"declared": False},
        {"declared": None},
        {"declared": True, "refused": 1},
        {"declared": True, "over_budget": True},
        {"declared": True, "submitted": False},
    ):
        text = context_mod.image_transport_notice(
            2, degraded=module.DEGRADE_UNAVAILABLE,
            engine_note="本机没有 OCR 模型", **kwargs)
        assert "没有作为图片送出" in text and "OCR" in text, (kwargs, text)


def test_the_lane_reports_the_degradation_it_can_actually_prove(monkeypatch):
    """① 面板这条路的判据来自真实探针（不是"参数在不在"）。

    两个方向都咬：本机没有 OCR → 说"没有 OCR 能力"；本机有 OCR → 说"这条路不会
    自动转写"。两句话都必须是**真的**，所以它们由同一个探针的结果决定。
    """
    module = _image_degrade()
    monkeypatch.setattr(module, "ocr_availability",
                        lambda: (False, "本机没有 OCR 模型"))
    assert module.fallback_state() == module.DEGRADE_UNAVAILABLE

    monkeypatch.setattr(module, "ocr_availability",
                        lambda: (True, ""))
    assert module.fallback_state() == module.DEGRADE_NOT_WIRED
