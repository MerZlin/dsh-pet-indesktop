# -*- coding: utf-8 -*-
"""R2-Final 任务 A：面板里的**旧数据迁移入口**（`pet/assistant/migrate_ui.py`）。

这一族盯的是"入口不撒谎"，不是重测迁移器本身（迁移器的 35 项在
`tests/test_harness_migration.py`，端到端在 `tests/test_assistant_harness_import.py`）：

1. **入口看得见**：设置页高级一层的「旧数据迁移 › 打开」→ 整页「旧数据迁移」（与设置/
   任务记录同一套页骨架）。2026-11-11 D3.3：入口从侧栏常驻项搬进设置页（一次性维护
   动作不该与「设置」「任务记录」平级），页本身与正文一字未动；
2. **默认只预览**：进页面不写任何东西，第一颗按钮就是 dry-run；结果里给出计数与导入束 id；
3. **导入要两次明确点击**：第一次只武装（按钮换成确认态），第二次才真跑；
4. **服务在跑就拒绝**：导入键禁用 + 写明原因；即使硬点也不会调迁移入口；
5. **进度 / 结果 / 拒绝项**都在页内：四阶进度签、失败原因、rejects 逐条（源文件原地保留）；
6. **只有一套迁移逻辑**：本模块不 import 迁移器，只调 `harness_import.run`；
7. **spawn 不弹控制台**：`pet-harness import` 的 `subprocess.run` 必须带 `CREATE_NO_WINDOW`；
   stdio 引擎打开连接前必须装好进程级护栏（`no_console`）——这是 R2-Final 取证里那个
   Windows Terminal 小窗口的修法（不是事后 SW_HIDE）。

隔离：Qt offscreen、`tmp_path` 数据根、不联网、不读真实用户目录。
"""
from __future__ import annotations

import ast
import os
import subprocess
import tempfile
import time
import types
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from pet.assistant import harness_import as import_mod  # noqa: E402
from pet.assistant import harness_session as session_mod  # noqa: E402
from pet.assistant import migrate_ui  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402
import sys

app = QApplication.instance() or QApplication([])

PRODUCT_ROOT = Path(__file__).resolve().parents[1]


def _pump(condition, budget: float = 20.0) -> bool:
    """事件循环推进直到条件成立（真实线程 + 排队信号，不靠 sleep 猜时序）。"""
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(condition())


class _Plan:
    """`harness_migration.BundlePlan.summary()` 的最小形状（迁移器给的就是这些键）。"""

    def __init__(self, *, records: int = 4, rejects: int = 0, rejected: list | None = None):
        self.summary = {
            "bundleId": "sha256:" + "0" * 64,
            "changed": True,
            "dryRun": True,
            "counts": {
                "session": {"files": 2, "imported": 2, "rejected": rejects, "messages": 6},
                "journal": {"turns": 3, "imported": 3, "rejected": 0, "events": 21},
                "job": {"files": 1, "imported": 1, "rejected": 0, "rows": 2},
                "wire": {"mint": 5, "blocked": 2},
                "unmappedFacts": 7,
                "records": records,
                "rejects": rejects,
            },
            "rejects": list(rejected or ()),
        }


class _Report(import_mod.MigrationReport):
    """真实 `MigrationReport` 加一个计划摘要（真实现里 `plan` 就是 summary 字典）。"""

    @classmethod
    def build(cls, *, ok=True, applied=False, steps=("plan",), rejects=(), errors=(),
              import_report=None, records=4, applied_events=None):
        plan = _Plan(records=records, rejects=len(rejects), rejected=list(rejects))
        report = cls(ok=ok, applied=applied, source_root="src", bundle_dir="bundle",
                     steps=tuple(steps), plan=dict(plan.summary), rejects=tuple(rejects),
                     errors=tuple(errors), elapsed_ms=12,
                     import_report=dict(import_report or {}))
        if applied_events is not None:
            report.import_report = {"eventsInserted": applied_events}
        return report


class _Runner:
    """替身**入口**（替换的仍是 `harness_import.run` 这一个函数，不是第二套迁移）。"""

    def __init__(self, *, preview=None, applied=None, raise_exc=None):
        self.calls: list[dict] = []
        self._preview = preview
        self._applied = applied
        self._raise = raise_exc

    def __call__(self, config, *, apply=False, progress=None, assistant=None, **_kwargs):
        self.calls.append({"apply": apply, "assistant": assistant})
        if progress is not None:
            for step in (("plan", "build", "verify", "import") if apply else ("plan",)):
                progress(step)
        if self._raise is not None:
            raise self._raise
        return self._applied if apply else self._preview


def _surface(*, runner=None, service_probe=None, lane=None, busy_probe=None):
    cfg = Config(base=Path(tempfile.gettempdir()) / "migrate-ui-cfg")
    return migrate_ui.MigrationSurface(
        cfg, None,
        runner=runner if runner is not None else _Runner(
            preview=_Report.build(), applied=_Report.build(
                applied=True, steps=("plan", "build", "verify", "import"))),
        service_probe=service_probe if service_probe is not None else (lambda _cfg: ""),
        lane=lane, busy_probe=busy_probe,
    )


def _panel(tmp_path):
    cfg = Config(base=tmp_path)
    service = _FakeService()
    return asst_panel.AssistantPanel(cfg, service=service), cfg


# ------------------------------------------------------------------ 1. 入口
def test_the_settings_page_carries_the_migration_entry_that_opens_a_whole_page(tmp_path):
    """D3.3 第 7 条改写：入口从侧栏第三颗搬进设置页高级一层。

    旧断言读的是 `rail.migration_button`（侧栏常驻）。现在侧栏**没有**这颗按钮，入口是
    设置页高级一层那一行（`drawer.rows["assistant_migration_entry"]` 的「打开」）。页骨架
    与正文的判据原样保留：整页接管主区、标题、唯一的返回出口、正文懒建且复用。
    """
    panel, _cfg = _panel(tmp_path)
    try:
        rail = panel.sidebar
        assert not hasattr(rail, "migration_button"), "侧栏不再常驻迁移入口"
        assert rail.entry_for_page(asst_panel.PAGE_MIGRATION) is None
        panel.show()
        app.processEvents()
        panel.open_settings()
        app.processEvents()
        assert panel.current_page() == asst_panel.PAGE_SETTINGS
        drawer = panel.settings_drawer
        assert "assistant_migration_entry" in drawer.rows
        host = panel.settings_host
        # 导航按钮现在是 "模型", "对话偏好", "记忆", "高级"
        next(button for button in host.nav.findChildren(QPushButton)
             if button.text() == "高级").click()
        app.processEvents()
        # B3：高级页的「更多」折叠层删掉了，迁移入口在「诊断与数据」组里（整组默认收起），
        # 所以要展开那一组才看得见——它仍然是"一次性维护动作不进首屏"的同一条裁决。
        assert drawer.rows["assistant_migration_entry"].isVisibleTo(panel) is False
        drawer.groups[2].set_detail_open(True)
        app.processEvents()
        entry = drawer.rows["assistant_migration_entry"].findChild(QPushButton, "assistantMigrationBtn")
        assert entry.isVisibleTo(panel) and entry.isEnabled()
        host._body.ensureWidgetVisible(entry)
        entry.click()
        app.processEvents()
        assert panel.current_page() == asst_panel.PAGE_MIGRATION
        page = panel.page_stack.currentWidget()
        assert page is panel.migration_page
        assert page.width() == panel.page_stack.width()
        assert page.height() == panel.page_stack.height()
        # 同一套页骨架：标题 + 唯一的出口
        assert asst_panel.PAGE_TITLES[asst_panel.PAGE_MIGRATION] == "旧数据迁移"
        assert panel.page_back_button().text() == "返回对话"
        # 页面正文按需建出来（进页才建，第二次进页复用同一份）
        assert isinstance(panel.migration_surface, migrate_ui.MigrationSurface)
        surface = panel.migration_surface
        panel.back_to_conversation()
        panel.open_settings()
        host.select("drawer")
        assert entry.isVisibleTo(panel)
        entry.click()
        app.processEvents()
        assert panel.current_page() == asst_panel.PAGE_MIGRATION
        assert panel.migration_surface is surface
        # 侧栏只剩两颗底部入口，且此刻都不点亮（迁移页没有侧栏入口了）
        assert bool(rail.settings_button.property("active")) is False
        assert bool(rail.task_log_button.property("active")) is False
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 2. 默认只预览
def test_preview_is_the_default_and_reports_counts_without_writing(tmp_path):
    runner = _Runner(preview=_Report.build())
    surface = _surface(runner=runner)
    try:
        assert surface.apply_enabled() is False, "没预览过就不许导入"
        assert surface.preview_enabled() is True
        assert surface.run_preview() is True
        assert _pump(lambda: not surface.busy())
        assert [call["apply"] for call in runner.calls] == [False], "第一次必须只是 dry-run"
        text = surface.result_text()
        assert "可以导入" in text
        assert "会话 2/2 个文件" in text and "消息 6 条" in text
        assert "回合 3/3" in text and "任务 1/2 行" in text
        assert "sha256:" in text, "导入束 id 要写出来（用户能对账）"
        assert surface.apply_enabled() is True, "预览通过之后才允许导入"
        assert surface.steps_state() == {"plan": migrate_ui.DONE, "build": migrate_ui.PENDING,
                                         "verify": migrate_ui.PENDING,
                                         "import": migrate_ui.PENDING}
    finally:
        surface.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 3. 两次明确点击
def test_apply_needs_two_explicit_clicks_and_runs_exactly_once():
    runner = _Runner(preview=_Report.build(), applied=_Report.build(
        applied=True, steps=("plan", "build", "verify", "import")))
    surface = _surface(runner=runner)
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert surface.apply_button.text() == migrate_ui.APPLY_LABEL

        # 第一次点击：只武装，不跑导入
        surface.run_apply()
        app.processEvents()
        assert [call["apply"] for call in runner.calls] == [False], "第一次点击不许写任何东西"
        assert surface.armed() is True
        assert surface.apply_button.text() == migrate_ui.APPLY_ARMED_LABEL
        assert not surface.cancel_button.isHidden(), "武装态要露出取消"

        # 第二次点击：真跑，且只跑一次
        assert surface.run_apply() is True
        assert _pump(lambda: not surface.busy())
        assert [call["apply"] for call in runner.calls] == [False, True]
        assert "已导入执行引擎" in surface.result_text()
        assert surface.apply_enabled() is False, "导入过之后不许再点一次"
        assert surface.armed() is False

        # 取消：武装态可以收回，收回之后点击又只是武装
        surface2 = _surface(runner=_Runner(preview=_Report.build()))
        try:
            surface2.run_preview()
            assert _pump(lambda: not surface2.busy())
            surface2.run_apply()
            surface2.disarm()
            assert surface2.armed() is False
            assert "已取消" in surface2.status_text()
        finally:
            surface2.deleteLater()
            _pump_deferred()
    finally:
        surface.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 4. 服务在跑就拒绝
def test_apply_is_refused_while_the_harness_is_serving():
    runner = _Runner(preview=_Report.build(), applied=_Report.build(applied=True))
    surface = _surface(runner=runner,
                       service_probe=lambda _cfg: "这个 profile 上执行引擎正在运行")
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert "执行引擎正在运行" in surface.refusal_text()
        assert surface.apply_enabled() is False
        # 硬点也一样：只得到同一句话，一个字节不写
        assert surface.run_apply() is False
        assert surface.armed() is False
        assert [call["apply"] for call in runner.calls] == [False]
        assert "执行引擎正在运行" in surface.status_text()
        # 探测抛错时按"服务在跑"处理（fail-closed）
        def boom(_cfg):
            raise RuntimeError("pipe probe exploded")

        surface2 = _surface(runner=runner, service_probe=boom)
        try:
            assert "探测不到" in surface2.refusal_text()
            assert surface2.apply_enabled() is False
        finally:
            surface2.deleteLater()
            _pump_deferred()
    finally:
        surface.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 5. 进度 / 失败 / 拒绝项
def test_progress_steps_are_marked_cumulatively_and_failure_points_at_the_step():
    runner = _Runner(preview=_Report.build(
        ok=False, steps=("plan", "build"), errors=("束校验没通过：record_digest_mismatch",)))
    surface = _surface(runner=runner)
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        states = surface.steps_state()
        assert states["plan"] == migrate_ui.DONE
        assert states["build"] == migrate_ui.DONE
        assert states["verify"] == migrate_ui.FAILED, "失败要落在第一个没走到的阶段"
        assert states["import"] == migrate_ui.PENDING
        labels = {step: label.text() for step, label in surface.step_labels.items()}
        assert labels["build"].endswith("·完成")
        assert labels["verify"].endswith("·失败")
        assert "record_digest_mismatch" in surface.result_text()
        assert surface.apply_enabled() is False, "失败之后不许导入"
    finally:
        surface.deleteLater()
        _pump_deferred()


def test_rejects_come_from_the_report_row_by_row_and_the_source_is_kept():
    rejected = [
        {"reason": "invalid_json", "file": "assistant/s-1.json",
         "detail": "第 3 行不是 JSON", "preservedInSource": True},
        {"reason": "identity_mismatch", "file": "assistant/journal/s-2/t-1.json",
         "detail": "会话 id 与文件名不符", "preservedInSource": True},
    ]
    surface = _surface(runner=_Runner(preview=_Report.build(rejects=rejected)))
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert surface.reject_rows() == rejected, "拒绝项必须是报告里那一份（不重算）"
        assert not surface.rejects_caption.isHidden()
        assert "2 份输入读不动" in surface.rejects_caption.text()
        assert "源文件仍在原地" in surface.rejects_caption.text()
        texts = [label.text() for label in surface._reject_labels]
        assert len(texts) == 2
        assert "invalid_json" in texts[0] and "assistant/s-1.json" in texts[0]
        assert "identity_mismatch" in texts[1]
    finally:
        surface.deleteLater()
        _pump_deferred()


def test_a_runner_exception_becomes_a_visible_failure_not_a_crash():
    surface = _surface(runner=_Runner(raise_exc=RuntimeError("boom")))
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert "RuntimeError: boom" in surface.result_text()
        assert surface.apply_enabled() is False
    finally:
        surface.deleteLater()
        _pump_deferred()


# ------------------------------------------------------------------ 6. 只有一套迁移逻辑
def test_the_surface_does_not_import_the_migration_engine():
    """入口只许调 `harness_import.run`：出现第二套迁移逻辑就是两条真相。"""
    source = (PRODUCT_ROOT / "pet/assistant/migrate_ui.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module:
                imported.add(node.module)
            # `from . import harness_import` 的 module 是空串：兄弟模块名在 names 里。
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    offenders = sorted(
        name for name in imported
        if "harness_migration" in name or "session_store" in name or "turn_journal" in name)
    assert offenders == [], f"迁移页不许自己读旧数据/自己建束：{offenders}"
    assert "harness_import" in imported
    # 也不许直接起子进程（`pet-harness import` 只能经 harness_import 那一处）
    assert "subprocess" not in imported


# ------------------------------------------------------------------ 7. 不弹控制台
def test_the_import_cli_is_spawned_without_a_console_window(monkeypatch):
    seen: list[dict] = []
    real_run = subprocess.run

    def fake_run(argv, **kwargs):
        seen.append({"argv": list(argv), "kwargs": dict(kwargs)})
        class _Done:
            stdout = '{"ok": true, "report": {"eventsInserted": 0}}'
            stderr = ""
            returncode = 0
        return _Done()

    monkeypatch.setattr(import_mod.subprocess, "run", fake_run)
    report, code, stderr = import_mod.run_import_cli(
        Path(tempfile.gettempdir()) / "store", Path(tempfile.gettempdir()) / "bundle",
        profile="profile:local", dry_run=True)
    assert code == 0 and report.get("ok") is True and stderr == ""
    assert seen and seen[0]["argv"][1] == "import"
    flags = int(seen[0]["kwargs"].get("creationflags") or 0)
    if os.name == "nt":
        assert flags & int(subprocess.CREATE_NO_WINDOW), (
            "pet-harness 是控制台程序：没有 CREATE_NO_WINDOW，windowed 宿主（桌宠）就会弹"
            "一个 Windows Terminal 窗口（R2-Final 取证）。这里读到的是 %r" % flags)
    else:  # pragma: no cover - 平台分支
        assert flags == 0
    assert import_mod.subprocess.run is fake_run, "测试替身没有泄漏到模块外"
    assert real_run is not fake_run


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_the_stdio_lane_installs_the_no_console_guard_before_spawning(monkeypatch):
    """stdio 形态的子进程是本 lane 自己养的：spawn 之前必须把进程级护栏装好。"""
    from pet import no_console

    calls: list[str] = []
    opened: list[dict] = []

    def fake_guard():
        calls.append("guard")
        return True

    def fake_open_stdio(root, **kwargs):
        opened.append({"root": root, "guard": list(calls)})
        raise RuntimeError("stop here")   # 不真起子进程

    monkeypatch.setattr(session_mod, "_ensure_child_process_guard", fake_guard)
    monkeypatch.setattr(session_mod.HarnessClient, "open_stdio", staticmethod(fake_open_stdio))
    assistant = session_mod.HarnessAssistant(
        engine=session_mod.ENGINE_STDIO,
        root=Path(tempfile.gettempdir()) / "stdio-lane",
        workspace=Path(tempfile.gettempdir()) / "stdio-lane" / "ws",
        script=None, approval="allow")
    with pytest.raises(RuntimeError):
        assistant._open_client()
    assert calls == ["guard"], "spawn 之前没装护栏"
    assert opened and opened[0]["guard"] == ["guard"], "护栏必须在 spawn 之前就位"

    # 护栏本体：Windows 上幂等且真的把 CREATE_NO_WINDOW 交给 Popen
    assert session_mod._ensure_child_process_guard() is True
    if os.name == "nt":
        assert getattr(subprocess.Popen.__init__, "_dsh_no_console", False), (
            "no_console.install() 没有把护栏装到 Popen 上")
    assert no_console.install() is True


# ------------------------------------------------------------------ 8. 面板自己的服务
class _FakeProcess:
    def __init__(self, pid=4242):
        self.pid = pid

    def alive(self) -> bool:
        return True


class _FakeSupervisor:
    """supervisor 的簿记：`_owned` 里有这个 profile = **本进程** spawn 的那一个。"""

    def __init__(self, profile, *, owned=True):
        self._owned = {profile: _FakeProcess()} if owned else {}


class _FakeAssistant:
    """面板那一份接线的替身：只提供迁移页关心的三个事实（root / profile / 谁起的服务）。

    `lease_mode` 故意可取 `shared`：真机上同一个进程第二次取连接拿到的就是 `shared`，
    而进程仍然是本进程 spawn 的——判据因此看 supervisor 的 `_owned`，不看 lease 的属性。
    """

    def __init__(self, root, *, owned=True, profile="profile:local", lease_mode="attached"):
        self.root = root
        self.profile_id = profile
        self._lease = types.SimpleNamespace(mode=lease_mode, owned_process=False)
        self._supervisor = _FakeSupervisor(profile, owned=owned)


class _FakeLane:
    def __init__(self, assistant):
        self.assistant = assistant


def _own_surface(tmp_path, *, owned=True, live=False, runner=None):
    """store 根与接线的 root 一致（= 面板自己起的服务），并让 service_probe 报"有服务"。"""
    cfg = Config(base=tmp_path)
    store = import_mod.harness_store(cfg)
    lane = _FakeLane(_FakeAssistant(store, owned=owned))
    surface = migrate_ui.MigrationSurface(
        cfg, None,
        runner=runner if runner is not None else _Runner(preview=_Report.build()),
        # 端点确实在跑（面板自己起的那个）——这正是真机上的常态
        service_probe=lambda _cfg: "这个 profile 上执行引擎正在运行",
        lane=lambda: lane,
        busy_probe=lambda: live,
    )
    return surface


def test_the_panels_own_idle_service_can_be_stopped_for_the_import(tmp_path):
    """默认引擎是 pipe，面板一列会话就会起服务：那条门禁不许被产品自己永远踩住。"""
    runner = _Runner(preview=_Report.build(),
                     applied=_Report.build(applied=True,
                                           steps=("plan", "build", "verify", "import")))
    surface = _own_surface(tmp_path, runner=runner)
    try:
        assert surface.refusal_text() == "", "自己起的服务、且没有回合在跑 —— 不该被判成拒绝"
        assert "面板自己起的 执行引擎会在导入时先停下" in surface.own_service_note()
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert surface.apply_enabled() is True
        surface.run_apply()      # 武装
        assert surface.armed() is True
        assert surface.run_apply() is True
        assert _pump(lambda: not surface.busy())
        applies = [call for call in runner.calls if call["apply"]]
        assert len(applies) == 1
        assert applies[0]["assistant"] is not None, (
            "导入必须把自己那份接线交给入口，让 `run` 先放开写锁（而不是让用户关掉面板）")
        preview = [call for call in runner.calls if not call["apply"]]
        assert preview and preview[0]["assistant"] is None, "dry-run 不需要停服务"
    finally:
        surface.deleteLater()
        _pump_deferred()


def test_a_foreign_service_is_still_refused(tmp_path):
    """别人的服务（attached：另一个窗口/headless 起的）不在我们能停的范围内。"""
    surface = _own_surface(tmp_path, owned=False)
    try:
        assert "执行引擎正在运行" in surface.refusal_text()
        assert surface.apply_enabled() is False
        assert surface.own_service_note() == ""
    finally:
        surface.deleteLater()
        _pump_deferred()


def test_a_live_turn_blocks_migration_even_on_our_own_service(tmp_path):
    """有回合在跑时为了迁移去停服务 = 把用户正在做的事打断，不许。"""
    surface = _own_surface(tmp_path, live=True)
    try:
        assert "这一轮还在跑" in surface.refusal_text()
        assert surface.apply_enabled() is False
    finally:
        surface.deleteLater()
        _pump_deferred()


def test_a_shared_lease_on_our_own_child_process_still_counts_as_ours(tmp_path):
    """真机踩到的形状：第二次取连接是 `mode="shared"`，但进程确实是本进程起的。

    `Lease.owned_process` 只对 `spawned`/`stdio` 为真，用它当判据会把产品自己的服务
    误判成"别人的服务"，于是迁移入口在面板里永远点不动。
    """
    cfg = Config(base=tmp_path)
    assistant = _FakeAssistant(import_mod.harness_store(cfg), owned=True, lease_mode="shared")
    assert migrate_ui._owns_service_process(assistant) is True
    foreign = _FakeAssistant(import_mod.harness_store(cfg), owned=False, lease_mode="attached")
    assert migrate_ui._owns_service_process(foreign) is False
    # 问不出证据时按"不归我"处理（fail-closed）
    assert migrate_ui._owns_service_process(object()) is False


# ------------------------------------------------------------------ 9. worker 存活兜底
def test_a_result_that_lands_after_the_surface_was_destroyed_is_discarded(tmp_path, caplog):
    """审计 P2-5：迁移面销毁后 worker 直接 `surface_signals.finished.emit` 会抛
    "Signal source has been deleted"（`threading.excepthook` 一条未处理异常）。
    修法：worker 只拿 `qt_delivery.live_signal` 造的 weakref 投递口；结局投不出去
    就记一句丢弃，迁移面 wrapper 也不再被 worker 帧持有。
    """
    import gc
    import logging
    import threading
    import weakref

    from PySide6.QtCore import QCoreApplication, QEvent

    started, release = threading.Event(), threading.Event()

    def runner(config, *, apply=False, progress=None, assistant=None, **_kwargs):
        started.set()
        assert release.wait(10), "屏障没有被放行"
        return _Report.build()

    surface = migrate_ui.MigrationSurface(
        Config(base=tmp_path), None, runner=runner, service_probe=lambda _cfg: "")
    ref = weakref.ref(surface)
    caught: list = []
    previous = threading.excepthook
    threading.excepthook = caught.append
    try:
        assert surface.run_preview() is True
        assert started.wait(10), "迁移线程没有起来"
        surface.deleteLater()
        QCoreApplication.sendPostedEvents(surface, QEvent.Type.DeferredDelete)
        del surface
        gc.collect()
        assert ref() is None, (
            "worker 帧里还留着迁移面：最后一次 Python 释放会落在非 GUI 线程，"
            "C++ 析构随之在那里发生")
        with caplog.at_level(logging.INFO):
            release.set()
            assert _pump(lambda: not any(
                t.name == "assistant-migrate" and t.is_alive()
                for t in threading.enumerate())), "迁移线程没有收口"
    finally:
        # 先放行并等 worker 收口，再换回原钩子：收尾那一刻的异常也要落进 `caught`。
        release.set()
        _pump(lambda: not any(t.name == "assistant-migrate" and t.is_alive()
                              for t in threading.enumerate()))
        threading.excepthook = previous

    assert caught == [], f"工作线程把异常抛给了 threading.excepthook：{caught}"
    said = [r.getMessage() for r in caplog.records if "旧数据迁移·结局" in r.getMessage()]
    assert said and "丢弃" in said[-1], [r.getMessage() for r in caplog.records]
