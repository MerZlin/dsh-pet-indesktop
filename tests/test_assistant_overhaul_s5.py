"""鱼群单开关页与拨动即存的面板级回归。"""
from contextlib import contextmanager
from copy import deepcopy

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QAbstractButton

from pet.assistant import ai_settings_entry, fish_catalog, fish_settings, settings_copy
from pet.assistant.ai_settings_client import PAGE_MODELS, ProbeResult
from pet.assistant.harness_config import HarnessConfigLink
from pet.assistant.panel import AssistantPanel
from pet.assistant.settings_visual import SettingsToggle
from pet.config import Config
from tests.test_assistant_fish_settings import StoreConnection, _document, app
from tests.test_assistant_panel import _FakeService, _pump_deferred

SIZES = [(860, 580), (940, 680), (1440, 900)]


class School(StoreConnection):
    fail_school = False

    def __init__(self):
        doc = _document()
        doc["fishSchool"] = {"enabled": True, "roles": [
            {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
             "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
             "enabled": True, "instructions": ""},
        ]}
        super().__init__(doc)

    def call(self, method, params):
        if self.fail_school and method == 'config.patch' and params['namespace'] == PAGE_MODELS:
            raise ConnectionRefusedError('offline')
        return super().call(method, params)


def settle(timeout=5.0):
    import time

    deadline = time.monotonic() + timeout
    while True:
        for _ in range(5):
            app.processEvents()
        busy = []
        for widget in app.topLevelWidgets():
            busy.extend(obj for obj in widget.findChildren(fish_settings.FishSettingsWidget)
                        if getattr(obj, "is_busy", lambda: False)())
        if not busy:
            for _ in range(2):
                app.processEvents()
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.005)


@contextmanager
def opened(root, store, size):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ai_settings_entry, 'connection_probe',
                      lambda target: ProbeResult(True, 'list_only', '已连接', models=[]))
        config = Config(base=root)
        config.set('assistant_harness_engine', 'off')
        panel = AssistantPanel(config, service=_FakeService())
        panel._config_link = lambda: HarnessConfigLink(lambda: store)
        try:
            panel.resize(*size)
            panel.show()
            panel.open_settings()
            host = panel.settings_host
            host.select('fish')
            settle()
            yield panel, host.ai_window().fish_widget
        finally:
            panel.close()
            panel.deleteLater()
            _pump_deferred()


def bounds(widget, parent):
    return QRect(widget.mapTo(parent, QPoint()), widget.size())


def activate(button):
    button.setFocus()
    QTest.keyClick(button, Qt.Key.Key_Space)
    settle()


def return_to_fish(panel):
    items = panel.settings_host.nav.findChildren(QAbstractButton, 'assistant-settings-nav-item')
    activate(next(b for b in items if b.category_key == 'fish'))


@pytest.mark.parametrize('size', SIZES)
def test_switch_group_and_pinned_save(tmp_path, size):
    with opened(tmp_path, School(), size) as (panel, fish):
        assert isinstance(fish.school_switch, SettingsToggle)
        assert len(fish.page_view.groups) == 1
        group = fish.page_view.groups[0]
        assert group.title_text == settings_copy.FISH_GROUP_SCHOOL
        assert [row.title_text for row in group.rows] == [settings_copy.FISH_SCHOOL_TITLE]
        assert fish.school_switch.isVisibleTo(fish.widget)
        assert fish.school_switch.width() > 0
        assert fish.school_row.accessibleDescription() == settings_copy.FISH_SCHOOL_DESC
        assert fish.school_switch.accessibleName() == settings_copy.FISH_SCHOOL_TITLE
        assert fish.save_button.isHidden(), "拨动即存后没有常驻保存键"
        footer = fish.footer
        before = bounds(footer, panel)
        scroll = fish.scroll.verticalScrollBar()
        for y in (scroll.maximum(), 0):
            scroll.setValue(y)
            settle()
            assert bounds(footer, panel) == before
            assert fish.scroll.horizontalScrollBar().maximum() == 0
            assert panel.settings_host._body.verticalScrollBar().maximum() == 0


def test_switch_updates_state_without_touching_saved_or_task_role(tmp_path):
    store = School()
    with opened(tmp_path, store, SIZES[0]) as (_, fish):
        task = dict(roleId='executor', roleName='力工肥鱼', kind='executor',
                    connectionId='conn:work', modelId='work-model', configRevision=1)
        snapshot = fish_catalog.role_rows(store.document, task_snapshot=task)
        committed = deepcopy(fish.document())
        fish.school_switch.click()
        settle()
        assert fish.school_switch.isChecked() is False
        assert not fish.has_unsaved_draft()
        assert store.writes == 1
        assert store.document['fishSchool'] == {'enabled': False}
        assert 'roles' not in store.document['fishSchool']
        # 历史快照不随配置变化重建
        assert fish_catalog.role_rows(store.document, task_snapshot=task) == snapshot
        assert snapshot[0].model_id == 'work-model' and snapshot[0].name == '力工肥鱼'
        assert store.document['connections'] == committed['connections']
        assert store.document['assistantModelRef'] == committed['assistantModelRef']


def test_failed_school_save_rolls_back_the_switch_on_reopen(tmp_path):
    store = School()
    with opened(tmp_path, store, SIZES[0]) as (panel, fish):
        store.fail_school = True
        fish.school_switch.click()
        settle()
        assert '鱼群配置没保存' in fish.status.text()
        assert fish.status.property('tone') == 'fail'
        assert fish.school_switch.isChecked() is True
        assert not fish.has_unsaved_draft()
        assert store.writes == 0 and fish.document() == store.document
        store.fail_school = False
        fish.school_switch.click()
        settle()
        assert store.writes == 1 and fish.school_switch.isChecked() is False
        assert not fish.has_unsaved_draft()
    with opened(tmp_path, store, SIZES[0]) as (_, fish):
        assert fish.school_switch.isChecked() is False
        assert not fish.has_unsaved_draft()


def _assert_no_success(panel, fish):
    notice = panel.settings_host.save_notice
    assert not notice.text() and not notice.isVisible() and not notice.expiry.isActive()
    assert '已保存' not in fish.status.text()
    assert panel.settings_host.header.height() == 0


def test_receipt_success_edit_failure_retry_and_expiry(tmp_path):
    store = School()
    with opened(tmp_path, store, SIZES[0]) as (panel, fish):
        notice = panel.settings_host.save_notice
        fish.school_switch.click()
        fish.wait_for_idle(5.0)
        settle()
        assert store.writes == 1
        assert store.document['fishSchool'] == {'enabled': False}
        assert notice.text() == '已保存' and notice.isVisible()
        assert notice.expiry.isActive() and not fish.status.isVisible()
        assert not fish.has_unsaved_draft()
        expired = QSignalSpy(notice.expiry.timeout)
        assert expired.wait(4000)
        settle()
        _assert_no_success(panel, fish)
        store.fail_school = True
        fish.school_switch.click()
        fish.wait_for_idle(5.0)
        settle()
        assert store.writes == 1
        assert '没保存' in fish.status.text()
        assert fish.school_switch.isChecked() is False
        _assert_no_success(panel, fish)
        store.fail_school = False
        fish.school_switch.click()
        fish.wait_for_idle(5.0)
        settle()
        assert store.writes == 2 and store.document['fishSchool'] == {'enabled': True}
        assert notice.isVisible() and notice.text() == '已保存' and notice.expiry.isActive()
        assert not fish.unsaved_mark.isVisible() and not fish.status.isVisible()


def test_model_page_success_receipt_survives_returning_to_a_clean_fish_page(tmp_path):
    store = School()
    with opened(tmp_path, store, SIZES[1]) as (panel, fish):
        host = panel.settings_host
        fish.school_switch.click()
        settle()
        assert not fish.has_unsaved_draft()
        assert store.writes == 1
        assert store.document['fishSchool'] == {'enabled': False}
        assert fish.unsaved_mark.isHidden()
        assert not fish.status.isVisible()
        assert host.save_notice.isVisible() and host.save_notice.expiry.isActive()
        host.select('models')
        settle()
        host.ai_window().saved.emit()
        settle()
        assert host.save_notice.isVisible() and host.save_notice.expiry.isActive()
        return_to_fish(panel)
        settle()
        assert fish.school_switch.isChecked() is False and store.writes == 1
        assert not fish.has_unsaved_draft()


def test_receipt_failure_clears_previous_notice(tmp_path):
    store = School()
    with opened(tmp_path, store, SIZES[0]) as (panel, fish):
        notice = panel.settings_host.save_notice
        fish.school_switch.click()
        fish.wait_for_idle(5.0)
        settle()
        assert notice.text() == '已保存'
        assert store.writes == 1
        store.fail_school = True
        fish.school_switch.click()
        fish.wait_for_idle(5.0)
        settle()
        assert not notice.text() and not notice.expiry.isActive() and not notice.isVisible()
        assert '没保存' in fish.status.text()
        assert not fish.has_unsaved_draft()
        assert fish.unsaved_mark.isHidden()
        assert fish.school_switch.isChecked() is False
        assert store.writes == 1
