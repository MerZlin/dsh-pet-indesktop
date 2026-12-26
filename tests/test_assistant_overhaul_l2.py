# -*- coding: utf-8 -*-
"""UI 专项 L2：旧数据迁移页「来源、只读预览与动作先于路径明细」。

判据：

1. 页面阅读顺序：来源摘要 → 预览/导入/重查动作 → 结果/拒绝项 → 可展开的路径明细；
   三条完整目录默认收在 `路径明细` 里，展开后可逐条选中并复制完整路径；
2. 只读预览真的零写入：对真实旧数据树跑 dry-run，整棵数据根逐字节不变、导入束目录不创建；
3. 既有迁移纪律保留：两次明确点击才导入、部分拒绝逐条显示且源文件原地保留、
   服务在跑拒绝导入、失败后可重新检查（重查不触发第二次迁移、不清掉失败与拒绝项）；
4. 三档窗口（860×580 / 940×680 / 1440×900）离屏下长目录折行、无横向滚动，
   来源与主操作仍在路径明细之前；导入进行中明确标出并禁用动作；
   返回对话再回到迁移页复用同一面且保留结果/拒绝项。
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication, QScrollArea  # noqa: E402

from pet.assistant import harness_import as import_mod  # noqa: E402
from pet.assistant import migrate_ui  # noqa: E402
from pet.assistant import panel as asst_panel  # noqa: E402
from pet.config import Config  # noqa: E402
from tests.test_assistant_panel import _FakeService, _pump_deferred  # noqa: E402

app = QApplication.instance() or QApplication([])

SIZES = ((860, 580), (940, 680), (1440, 900))
LONG_PATHS = {
    "source": "D:/工作区/科研实训/2026年冬季学期/很长的旧数据目录名称用于验证折行/"
              + "nested/" * 3 + "source-" + "s" * 48,
    "bundle": "D:/工作区/科研实训/2026年冬季学期/很长的导入束目录名称用于验证折行/"
              + "bundles/" * 2 + "bundle-" + "b" * 48,
    "store": "D:/工作区/科研实训/2026年冬季学期/很长的执行引擎数据库目录名称用于验证折行/"
             + "store/" * 2 + "store-" + "t" * 48,
}
REJECTED = [
    {"reason": "invalid_json", "file": "assistant/s-1.json",
     "detail": "第 3 行不是 JSON", "preservedInSource": True},
    {"reason": "identity_mismatch",
     "file": "assistant/journal/s-2/t-1.json",
     "detail": "会话 id 与文件名不符", "preservedInSource": True},
]


def _settle() -> None:
    for _ in range(8):
        app.processEvents()


def _pump(condition, budget: float = 15.0) -> bool:
    deadline = time.monotonic() + budget
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(condition())


def _report(*, ok=True, applied=False, steps=("plan",), rejects=(), errors=(),
            elapsed_ms=12):
    counts = {
        "session": {"files": 2, "imported": 2, "rejected": len(rejects),
                    "messages": 6},
        "journal": {"turns": 3, "imported": 3, "rejected": 0, "events": 21},
        "job": {"files": 1, "imported": 1, "rejected": 0, "rows": 2},
        "wire": {"mint": 5, "blocked": 2},
        "unmappedFacts": 7,
        "records": 4,
        "rejects": len(rejects),
    }
    plan = {
        "bundleId": "sha256:" + "0" * 64,
        "changed": True,
        "dryRun": True,
        "counts": counts,
        "rejects": list(rejects),
    }
    return import_mod.MigrationReport(
        ok=ok, applied=applied, source_root=LONG_PATHS["source"],
        bundle_dir=LONG_PATHS["bundle"], steps=tuple(steps), plan=plan,
        rejects=tuple(rejects), errors=tuple(errors), elapsed_ms=elapsed_ms)


class _Runner:
    def __init__(self, *, preview=None, applied=None, raise_exc=None):
        self.calls: list[dict] = []
        self._preview = preview
        self._applied = applied
        self._raise = raise_exc

    def __call__(self, config, *, apply=False, progress=None, assistant=None, **_kw):
        self.calls.append({"apply": apply, "assistant": assistant})
        if progress is not None:
            for step in (("plan", "build", "verify", "import") if apply else ("plan",)):
                progress(step)
        if self._raise is not None:
            raise self._raise
        return self._applied if apply else self._preview


class _BlockingRunner:
    """真实线程 + 屏障：让界面停在「正在导入」这一刻，可被检查与截图。"""

    def __init__(self, *, preview, applied):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: list[bool] = []
        self._preview = preview
        self._applied = applied

    def __call__(self, config, *, apply=False, progress=None, assistant=None, **_kw):
        self.calls.append(apply)
        if not apply:
            if progress is not None:
                progress("plan")
            return self._preview
        if progress is not None:
            progress("plan")
        self.started.set()
        assert self.release.wait(15.0), "屏障没有被放行"
        if progress is not None:
            for step in ("build", "verify", "import"):
                progress(step)
        return self._applied


def _expected_paths() -> dict:
    return {key: str(Path(value)) for key, value in LONG_PATHS.items()}


def _patch_long_paths(monkeypatch) -> None:
    monkeypatch.setattr(import_mod, "default_source",
                        lambda _cfg: Path(LONG_PATHS["source"]))
    monkeypatch.setattr(import_mod, "default_bundle",
                        lambda _cfg: Path(LONG_PATHS["bundle"]))
    monkeypatch.setattr(import_mod, "harness_store",
                        lambda _cfg: Path(LONG_PATHS["store"]))


def _surface(tmp_path, runner=None, *, service_probe=None, config=None):
    cfg = config if config is not None else Config(base=tmp_path / "cfg")
    return migrate_ui.MigrationSurface(
        cfg, None,
        runner=runner if runner is not None else _Runner(preview=_report()),
        service_probe=service_probe if service_probe is not None else (lambda _cfg: ""),
    )


def _panel(tmp_path, monkeypatch, runner, size=(940, 680)):
    from pet.assistant.harness_config import HarnessConfigLink
    from tests.test_assistant_ai_window_entry import FakeConnection

    monkeypatch.setattr(import_mod, "run", runner)
    monkeypatch.setattr(import_mod, "service_running", lambda _cfg: "")
    _patch_long_paths(monkeypatch)
    cfg = Config(base=tmp_path / f"cfg-{size[0]}x{size[1]}")
    panel = asst_panel.AssistantPanel(cfg, service=_FakeService())
    connection = FakeConnection()
    panel._config_link = lambda: HarnessConfigLink(lambda: connection)
    panel.resize(*size)
    panel.show()
    _settle()
    panel.open_migration()
    _settle()
    return panel


def _close_panel(panel) -> None:
    panel.close()
    panel.deleteLater()
    _pump_deferred()
    _settle()


def _snapshot_tree(root: Path) -> dict:
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            info = path.stat()
            out[path.relative_to(root).as_posix()] = (
                info.st_size, info.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest())
    return out


# ================================================== 1. 来源/动作先于路径明细
def test_source_preview_and_actions_precede_path_details(tmp_path, monkeypatch):
    _patch_long_paths(monkeypatch)
    surface = _surface(tmp_path, _Runner(preview=_report()))
    surface.resize(900, 640)
    surface.show()
    _settle()
    try:
        assert hasattr(surface, "source_summary"), "页面缺少「来源」摘要"
        assert hasattr(surface, "source_card")
        assert hasattr(surface, "paths_toggle"), "路径明细缺少可展开/收起入口"
        assert hasattr(surface, "facts")
        summary = surface.source_summary
        assert summary.isVisibleTo(surface)
        assert "来源" in summary.text() or "旧版助手" in summary.text(), summary.text()
        assert "只读" in summary.text(), "来源摘要要说明旧数据只读"
        assert surface.paths_open() is False, "路径明细默认收起"
        assert surface.facts.isVisibleTo(surface) is False
        assert surface.paths_toggle.text() and "路径" in surface.paths_toggle.text()

        layout = surface.layout()
        source_index = layout.indexOf(surface.source_card)
        actions_index = layout.indexOf(surface.actions_row)
        toggle_index = layout.indexOf(surface.paths_toggle)
        facts_index = layout.indexOf(surface.facts)
        assert min(source_index, actions_index, toggle_index, facts_index) >= 0, (
            source_index, actions_index, toggle_index, facts_index)
        assert source_index < actions_index, "来源要先于预览与动作"
        assert actions_index < toggle_index, "预览与动作要先于路径明细"
        assert toggle_index < facts_index, "路径明细本体在展开入口之后"

        source_y = surface.source_card.mapTo(surface, QPoint(0, 0)).y()
        preview_y = surface.preview_button.mapTo(surface, QPoint(0, 0)).y()
        toggle_y = surface.paths_toggle.mapTo(surface, QPoint(0, 0)).y()
        assert source_y < preview_y < toggle_y, (source_y, preview_y, toggle_y)

        surface.paths_toggle.click()
        _settle()
        assert surface.paths_open() is True
        assert surface.facts.isVisibleTo(surface) is True
        assert "收起" in surface.paths_toggle.text()
        facts_y = surface.facts.mapTo(surface, QPoint(0, 0)).y()
        assert facts_y > preview_y, "展开后的路径明细仍留在动作之后"
        surface.paths_toggle.click()
        _settle()
        assert surface.paths_open() is False
        assert surface.facts.isVisibleTo(surface) is False
    finally:
        surface.close()
        surface.deleteLater()
        _pump_deferred()


def test_path_details_expand_and_copy_each_full_directory(tmp_path, monkeypatch):
    _patch_long_paths(monkeypatch)
    surface = _surface(tmp_path, _Runner(preview=_report()))
    surface.resize(900, 640)
    surface.show()
    _settle()
    try:
        expected = _expected_paths()
        assert hasattr(surface, "set_paths_open"), "缺少展开/收起路径明细的公开接缝"
        assert hasattr(surface, "copy_path"), "缺少复制完整目录路径的接缝"
        labels = {
            "source": surface.source_value,
            "bundle": surface.bundle_value,
            "store": surface.store_value,
        }
        for key, label in labels.items():
            assert label.text() == expected[key], "完整目录文本不许被截断"
            assert label.toolTip() == expected[key]
            assert bool(label.textInteractionFlags()
                        & Qt.TextInteractionFlag.TextSelectableByMouse)
            assert label.isVisibleTo(surface) is False, "路径明细默认收起"

        surface.set_paths_open(True)
        _settle()
        clipboard = QGuiApplication.clipboard()
        assert clipboard is not None
        for key, label in labels.items():
            assert label.isVisibleTo(surface)
            button = surface.copy_buttons[key]
            assert button.isVisibleTo(surface)
            clipboard.clear()
            button.click()
            _settle()
            assert clipboard.text() == expected[key], (
                key, clipboard.text(), expected[key])
            assert surface.copy_note.isVisibleTo(surface)
            assert "已复制" in surface.copy_note.text(), surface.copy_note.text()
    finally:
        surface.close()
        surface.deleteLater()
        _pump_deferred()


# ================================================== 2. 三档窗口长目录几何
@pytest.mark.parametrize("width,height", SIZES)
def test_long_directories_wrap_and_actions_stay_before_details_at_three_sizes(
        tmp_path, monkeypatch, width, height):
    runner = _Runner(preview=_report(rejects=REJECTED))
    panel = _panel(tmp_path, monkeypatch, runner, size=(width, height))
    try:
        assert panel.current_page() == asst_panel.PAGE_MIGRATION
        surface = panel.migration_surface
        scroll = panel.migration_page.findChild(QScrollArea, "assistant-page-scroll")
        assert scroll is not None
        assert scroll.horizontalScrollBar().maximum() == 0, (
            width, scroll.horizontalScrollBar().maximum())
        assert surface.paths_open() is False
        assert surface.facts.isVisibleTo(panel) is False

        preview_box = surface.preview_button.rect().translated(
            surface.preview_button.mapTo(panel, QPoint(0, 0)))
        toggle_box = surface.paths_toggle.rect().translated(
            surface.paths_toggle.mapTo(panel, QPoint(0, 0)))
        assert preview_box.bottom() < toggle_box.top(), (
            "首屏动作要排在路径明细之前", width, preview_box, toggle_box)
        assert toggle_box.bottom() <= scroll.viewport().height() + 60, (
            "折叠态路径明细入口应在首屏可见范围附近", width, toggle_box)

        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert surface.reject_rows() == REJECTED
        surface.set_paths_open(True)
        _settle()

        labels = (surface.source_value, surface.bundle_value, surface.store_value)
        expected = _expected_paths()
        assert [label.text() for label in labels] == [
            expected["source"], expected["bundle"], expected["store"]]
        content = scroll.widget()
        for label in labels:
            assert label.isVisibleTo(panel)
            assert label.wordWrap() is True
            assert label.toolTip() == label.text()
            assert bool(label.textInteractionFlags()
                        & Qt.TextInteractionFlag.TextSelectableByMouse)
            assert label.height() + 1 >= label.heightForWidth(label.width()), (
                width, label.height(), label.heightForWidth(label.width()))
            assert label.height() > label.fontMetrics().height() + 2, (
                "长目录没有折行", width, label.height(), label.width())
            box = label.rect().translated(label.mapTo(content, QPoint(0, 0)))
            assert box.right() <= content.width(), (
                width, box, content.width())
        assert scroll.horizontalScrollBar().maximum() == 0, (
            width, scroll.horizontalScrollBar().maximum())
        for button in surface.copy_buttons.values():
            box = button.rect().translated(button.mapTo(content, QPoint(0, 0)))
            assert box.right() <= content.width(), (width, box, content.width())
    finally:
        _close_panel(panel)


# ================================================== 3. 只读预览零写入
def test_real_dry_run_preview_writes_nothing_and_keeps_rejects(tmp_path):
    from tests.test_harness_migration import _rich_tree

    cfg = Config(base=tmp_path / "data")
    _rich_tree(cfg)
    source = import_mod.default_source(cfg)
    bad = source / "badjson0000000000000000000000000.json"
    bad.write_bytes(b'{"session_id": "badjson", "messages": [')
    before = _snapshot_tree(tmp_path)

    surface = migrate_ui.MigrationSurface(
        cfg, None, runner=import_mod.run, service_probe=lambda _cfg: "")
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        report = surface.report()
        assert report is not None
        assert report.ok is True and report.applied is False
        assert tuple(report.steps) == ("plan",)
        assert _snapshot_tree(tmp_path) == before, (
            "只读预览不许改数据根里的任何文件（含配置、旧数据与源树 mtime）")
        assert not import_mod.default_bundle(cfg).exists(), "dry-run 不许创建导入束目录"
        assert not import_mod.harness_store(cfg).exists(), "dry-run 不许创建 store"
        assert any(str(row.get("file", "")) == bad.name for row in report.rejects)
        assert "可以导入" in surface.result_text()
        assert surface.apply_enabled() is True
        assert surface.source_value.text() == str(
            import_mod.default_source(cfg))
    finally:
        surface.close()
        surface.deleteLater()
        _pump_deferred()


# ================================================== 4. 拒绝项 / 重查 / 失败保留
def test_recheck_refreshes_gate_and_preserves_rejects_and_failure(tmp_path):
    state = {"running": "这个 profile 上执行引擎正在运行"}
    runner = _Runner(preview=_report(rejects=REJECTED))
    surface = _surface(tmp_path, runner,
                       service_probe=lambda _cfg: state["running"])
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert surface.reject_rows() == REJECTED
        assert not surface.rejects_caption.isHidden()
        assert "2 份输入读不动" in surface.rejects_caption.text()
        assert "源文件仍在原地" in surface.rejects_caption.text()
        assert surface.apply_enabled() is False
        assert "执行引擎正在运行" in surface.refusal_text()

        state["running"] = ""
        calls_before = len(runner.calls)
        surface.refresh_button.click()
        _settle()
        assert len(runner.calls) == calls_before, "重新检查不是重新迁移"
        assert surface.refusal_text() == ""
        assert surface.apply_enabled() is True
        assert surface.reject_rows() == REJECTED, "重查后拒绝项仍在"
        assert "可以导入" in surface.result_text(), "重查不清掉上次结果"
    finally:
        surface.close()
        surface.deleteLater()
        _pump_deferred()

    failure = _report(ok=False, steps=("plan", "build"),
                      errors=("束校验没通过：record_digest_mismatch",),
                      rejects=REJECTED[:1])
    fail_runner = _Runner(preview=failure)
    fail_surface = _surface(tmp_path / "fail", fail_runner)
    try:
        fail_surface.run_preview()
        assert _pump(lambda: not fail_surface.busy())
        result = fail_surface.result_text()
        assert "record_digest_mismatch" in result
        assert fail_surface.reject_rows() == REJECTED[:1]
        assert fail_surface.step_labels["verify"].text().endswith("·失败")
        calls_before = len(fail_runner.calls)
        fail_surface.refresh_button.click()
        _settle()
        assert len(fail_runner.calls) == calls_before
        assert fail_surface.result_text() == result, "失败结果要保留到下一次运行"
        assert fail_surface.reject_rows() == REJECTED[:1]
        assert fail_surface.preview_enabled() is True
        assert fail_surface.refresh_button.isEnabled() is True
        assert fail_surface.apply_enabled() is False
        # 失败之后仍可重新预览一次并得到新结果
        fail_runner._preview = _report()
        assert fail_surface.run_preview() is True
        assert _pump(lambda: not fail_surface.busy())
        assert "可以导入" in fail_surface.result_text()
        assert fail_surface.apply_enabled() is True
    finally:
        fail_surface.close()
        fail_surface.deleteLater()
        _pump_deferred()


# ================================================== 5. 导入进行中 / 返回保留
def test_import_in_progress_is_marked_and_actions_are_disabled(tmp_path):
    runner = _BlockingRunner(
        preview=_report(rejects=REJECTED[:1]),
        applied=_report(applied=True, steps=("plan", "build", "verify", "import")))
    surface = _surface(tmp_path, runner, config=Config(base=tmp_path / "cfg"))
    surface.resize(900, 640)
    surface.show()
    _settle()
    try:
        surface.run_preview()
        assert _pump(lambda: not surface.busy())
        assert surface.apply_button.isEnabled()
        surface.run_apply()  # 武装
        assert surface.armed() is True
        assert surface.run_apply() is True  # 开始导入
        assert runner.started.wait(10.0), "导入线程没有起来"
        assert _pump(lambda: surface.busy()
                     and surface.steps_state().get("plan") == migrate_ui.DONE)
        assert "正在导入" in surface.status_text(), surface.status_text()
        assert surface.preview_enabled() is False
        assert surface.apply_button.isEnabled() is False
        assert surface.refresh_button.isEnabled() is False
        assert surface.cancel_button.isEnabled() is False
        assert surface.result_label.isHidden() is True, "导入未结束不显示旧结果"
        assert surface.facts.isVisibleTo(surface) is False
        runner.release.set()
        assert _pump(lambda: not surface.busy())
        assert "已导入执行引擎" in surface.result_text()
        assert surface.apply_enabled() is False
    finally:
        runner.release.set()
        _pump(lambda: not surface.busy())
        surface.close()
        surface.deleteLater()
        _pump_deferred()


def test_failure_recheck_back_and_return_keep_the_same_surface_and_state(
        tmp_path, monkeypatch):
    failing = _Runner(preview=_report(
        ok=False, steps=("plan", "build"),
        errors=("束校验没通过：record_digest_mismatch",),
        rejects=REJECTED[:1]))
    panel = _panel(tmp_path, monkeypatch, failing)
    try:
        assert panel.current_page() == asst_panel.PAGE_MIGRATION
        surface = panel.migration_surface
        surface.preview_button.click()
        assert _pump(lambda: not surface.busy())
        result = surface.result_text()
        assert "record_digest_mismatch" in result
        assert surface.reject_rows() == REJECTED[:1]
        surface.refresh_button.click()
        _settle()
        assert surface.result_text() == result
        assert surface.reject_rows() == REJECTED[:1]

        panel.back_to_conversation()
        _settle()
        assert panel.current_page() == asst_panel.PAGE_CONVERSATION
        panel.open_migration()
        _settle()
        assert panel.current_page() == asst_panel.PAGE_MIGRATION
        assert panel.migration_surface is surface, "返回重进应复用同一迁移面"
        assert surface.result_text() == result, "返回重进后结果仍在"
        assert surface.reject_rows() == REJECTED[:1], "返回重进后拒绝项仍在"
        assert surface.preview_enabled() is True
        assert surface.refresh_button.isEnabled() is True
        assert surface.apply_enabled() is False
        assert len(failing.calls) == 1, "重查与返回都没有偷偷再跑迁移"
    finally:
        _close_panel(panel)
