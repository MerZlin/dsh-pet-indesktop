"""模型首屏与实际连接目录、探测、写入的对应关系。"""

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel

from pet.assistant.ai_settings_client import ProbeResult
from tests import test_assistant_model_list as catalog


def _rect(w, viewport):
    return w.rect().translated(w.mapTo(viewport, QPoint()))


def _settle():
    import time
    from PySide6.QtWidgets import QApplication

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        catalog.app.processEvents()
        windows = [w for w in QApplication.allWidgets()
                   if callable(getattr(w, "is_busy", None))]
        if not any(w.is_busy() for w in windows):
            break
        time.sleep(0.001)
    for _ in range(4):
        catalog.app.processEvents()


@pytest.fixture
def show():
    windows = []

    def open_window(document, probe=None):
        window, connection = catalog.build(document, probe=probe)
        windows.append(window)
        window.resize(654, 460)
        window.show()
        _settle()
        return window, connection

    yield open_window
    for window in windows:
        catalog.teardown(window)


def _pick(combo, value):
    index = combo.findData(value)
    assert index >= 0
    combo.setCurrentIndex(index)
    combo.activated.emit(index)
    _settle()


def test_long_catalog_overview_precedes_custom_parameters(show):
    doc = catalog.two_connections()
    first = doc['connections'][0]
    first['baseUrl'] = 'https://team.example.invalid/v1'
    first['models'][:0] = [{'id': 'branch-' + 'abc' * 50 + str(i)} for i in range(8)]
    w, _ = show(doc)
    assert w._connection_group.disclosure is None and w.provider_combo.isVisibleTo(w)
    viewport = w.model_scroll.viewport()
    for control in (w.model_list.fetch_button, w.model_list.add_button):
        assert viewport.rect().contains(_rect(control, viewport)), control.objectName()
    visible = {label.text() for label in w.model_page.findChildren(QLabel)
               if label.isVisible() and viewport.rect().contains(_rect(label, viewport))}
    assert {'ds-a', '当前模型'} <= visible
    w._connection_group.set_detail_open(True)
    w.model_scroll.ensureWidgetVisible(w.connection_combo, 0, 0)
    _settle()
    assert w.connection_combo.isHidden()
    w.model_scroll.verticalScrollBar().setValue(0)
    _settle()
    assert viewport.rect().contains(_rect(w.add_connection_button, viewport))
    w.model_scroll.ensureWidgetVisible(w.provider_combo, 0, 0)
    _settle()
    assert w.model_scroll.horizontalScrollBar().maximum() == 0
    assert w.base_url_edit.width() == w.model_list.width() > 280
    assert all(c.width() <= 280 for c in (w.connection_combo, w.provider_combo,
                                         w.protocol_combo, w.auth_combo))
    # 密钥框与「未保存/已保存」状态标签同行（固定 260px），不顶破组右缘也不压状态文案。
    assert w.api_key_edit.width() >= 240
    assert _rect(w.api_key_edit, w.model_page).right() <= _rect(w._connection_group, w.model_page).right()
    assert _rect(w.key_status, w.model_page).left() > _rect(w.api_key_edit, w.model_page).right()
    w.model_list.add_button.click()
    _settle()
    edit = w.model_list.add_edit
    assert edit.hasFocus() and viewport.rect().contains(_rect(edit, viewport))
    assert edit.width() <= 280
    QTest.keyClick(edit, Qt.Key.Key_Escape)
    assert edit.isHidden() and w.model_list.add_button.hasFocus()
    w.model_list.key_button.click()
    _settle()
    assert w.api_key_edit.hasFocus() and viewport.rect().contains(_rect(w.api_key_edit, viewport))


def test_first_entry_has_no_blank_picker_or_automatic_request(show):
    calls = []
    w, connection = show({}, lambda target: calls.append(True))
    assert w.connection_combo.isHidden()
    assert w.add_connection_button.isVisible() and w.provider_combo.isVisible()
    assert w.base_url_edit.isVisible() and not connection.patches()
    assert not calls
    # 单列流固定「模型 → 能力 → 服务商 → 密钥」，空态不换组序（保持肌肉记忆）；
    # 获取/添加仍在首屏模型组顶部，密钥字段可一次滚动完整露出且无横向溢出。
    assert (_rect(w._models_group, w.model_page).bottom()
            < _rect(w._connection_group, w.model_page).top())
    viewport = w.model_scroll.viewport()
    for control in (w.model_list.fetch_button, w.model_list.add_button):
        assert viewport.rect().contains(_rect(control, viewport)), control.objectName()
    assert w.model_scroll.horizontalScrollBar().maximum() == 0
    w._focus_key()
    _settle()
    assert w.api_key_edit.hasFocus() and viewport.rect().contains(_rect(w.api_key_edit, viewport))
    assert w.provider_combo.currentText() == '自定义' or w.base_url_edit.text()


def test_first_add_creates_only_the_requested_connection(show):
    w, connection = show({})
    w.activateWindow()
    _settle()
    QTest.mouseClick(w.add_connection_button, Qt.MouseButton.LeftButton)
    _settle()
    assert len(connection.patches()) == 1
    assert len(connection.document['connections']) == w.connection_combo.count() == 1
    assert w.base_url_edit.text() and w.provider_combo.hasFocus()
    assert w.model_list.fetch_button.isVisible()


def test_catalog_switch_is_separate_from_default_and_manual_input(show):
    doc = catalog.two_connections()
    doc['connections'][1]['models'][0]['id'] = 'ds-a'
    w, connection = show(doc)
    w.model_list.add_button.click()
    w.model_list.add_edit.setText('unfinished-one')
    _pick(w.connection_combo, 'conn:two')
    assert w.model_list.add_edit.isHidden() and not w.model_list.add_edit.text()
    assert w.model_list.models() == ['ds-a', 'claude-b'] and not w.model_list.in_use
    assert connection.document['assistantModelRef']['connectionId'] == 'conn:one'
    catalog.row_of(w, 'claude-b').default_button.click()
    _settle()
    assert w.model_list.in_use == 'claude-b'
    _pick(w.connection_combo, 'conn:one')
    assert w.model_list.models() == ['ds-a', 'ds-b'] and not w.model_list.in_use
    w.reload()
    assert w.wait_for_idle()
    assert w.connection_combo.currentData() == 'conn:two'
    assert w.model_list.in_use == 'claude-b'


def test_newly_selected_first_default_and_count_match_the_receipt(show):
    w, connection = show(catalog.empty_connection())
    w.model_list.add_button.click()
    w.model_list.add_edit.setText('first-model')
    QTest.keyClick(w.model_list.add_edit, Qt.Key.Key_Return)
    _settle()
    assert w.model_list.in_use == connection.document['assistantModelRef']['modelId'] == 'first-model'
    assert '1 个模型' in w.connection_combo.currentText()
    assert w.model_list.add_button.hasFocus()


@pytest.mark.parametrize('protocol', ['openai_chat', 'openai_responses', 'anthropic_messages',
                                      'gemini_generate_content'])
def test_only_openai_chat_offers_no_auth(show, protocol):
    w, _ = show(catalog.empty_connection())
    _pick(w.protocol_combo, protocol)
    assert (w.auth_combo.findData('none') >= 0) == (protocol == 'openai_chat')


def test_no_auth_sends_neither_pending_key_nor_saved_reference(show):
    calls = []

    def probe(target):
        calls.append((target['inferenceProbe'], bool(target['apiKey']), bool(target['credentialRef'])))
        return ProbeResult(True, 'list_only', '', ['ds-a', 'ds-b'])

    doc = catalog.two_connections()
    doc['connections'][0]['authMode'] = 'none'
    w, _ = show(doc, probe)
    assert catalog.pump_until(lambda: calls and w.model_list.fetch_button.isEnabled())
    assert '尚未测试对话' in w.status.text()
    w.api_key_edit.setText('pending-only')
    w.inference_probe_check.setChecked(True)
    w.test_button.click()
    assert catalog.pump_until(lambda: len(calls) == 2 and w.test_button.isEnabled())
    assert calls == [(False, False, False), (True, False, False)]
    assert w.save_key_button.isVisible()
    w.api_key_edit.setText('   ')
    assert not w.save_key_button.isVisible()


def test_custom_model_test_uses_only_the_selected_inference_protocol(show):
    import io
    from urllib.error import HTTPError

    from pet.assistant import probe_copy
    from pet.assistant.ai_settings_client import probe_connection

    requests = []

    def respond(request, timeout):
        requests.append((request.get_method(), request.selector))
        if request.get_method() == 'GET':
            return io.BytesIO(b'{"data":[{"id":"ds-a"}]}')
        raise HTTPError(request.full_url, 404, 'model unavailable', {}, None)

    def probe(target):
        return probe_connection(target, opener=respond, inference_probe=target['inferenceProbe'])

    doc = catalog.two_connections()
    doc['connections'][0]['baseUrl'] = 'https://team.example.invalid/v1'
    w, connection = show(doc, probe)
    assert catalog.pump_until(lambda: requests and w.test_button.isEnabled())
    assert requests == [('GET', '/v1/models')]
    requests.clear()
    _pick(w.protocol_combo, 'openai_responses')
    assert connection.document['connections'][0]['protocol'] == 'openai_responses'
    writes = len(connection.patches())
    w.test_button.click()
    assert catalog.pump_until(w.test_button.isEnabled)
    assert requests == [('GET', '/v1/models'), ('POST', '/v1/responses')]
    assert w.status.text() == probe_copy.text_for('model_unavailable', code='404')
    assert w.status.property('tone') == 'fail'
    assert w.protocol_combo.currentData() == 'openai_responses'
    assert len(connection.patches()) == writes


def test_custom_list_timeout_preserves_the_retry_reason(show):
    from pet.assistant import probe_copy

    def probe(target):
        return ProbeResult(False, 'timeout', '', tried=target['protocolCandidates'])

    w, connection = show(catalog.empty_connection(), probe)
    assert catalog.pump_until(lambda: w.status.text() and w.test_button.isEnabled())
    assert w.status.text() == probe_copy.text_for('timeout')
    assert w.status.property('tone') == 'fail'
    assert not connection.patches()


def test_discovery_does_not_cover_a_write_conflict(show):
    w, connection = show(catalog.empty_connection())
    original = connection.call

    def conflict(method, params=None):
        if method == 'config.patch':
            return {'kind': 'config.patch.conflict', 'namespace': params['namespace'],
                    'currentRevision': 8, 'currentDocument': connection.document,
                    'draft': params['patch'], 'differences': []}
        return original(method, params)

    connection.call = conflict
    w._probe = lambda target: ProbeResult(True, 'list_only', '', ['mine'])
    w.model_list.fetch_button.click()
    assert catalog.pump_until(lambda: w.rebase_button.isVisible() and w.test_button.isEnabled())
    assert '没被写进去' in w.status.text()
    assert '尚未测试提问' in w.status.text() and '已更新' not in w.status.text()
    assert w.model_list.models() == ['mine']
    connection.call = original
    w.rebase_button.click()
    _settle()
    assert connection.patches()[-1]['expectedRevision'] == 8
    assert connection.document['assistantModelRef']['modelId'] == 'mine'


@pytest.mark.parametrize('failure', ['conflict', 'offline', 'key'])
def test_latest_write_replaces_header_receipt_and_retry_restores_it(tmp_path, monkeypatch, failure):
    from pet.assistant import ai_settings_entry, fish_settings, settings_copy
    from pet.assistant.harness_config import HarnessConfigLink
    from pet.assistant.panel import AssistantPanel
    from pet.chat.models import SecretStore
    from pet.config import Config
    from tests.test_assistant_panel import _FakeService, _pump_deferred

    monkeypatch.setattr(ai_settings_entry, 'connection_probe',
                        lambda target: ProbeResult(False, 'unreachable', ''))
    monkeypatch.setattr(SecretStore, 'get', lambda *args: None)
    monkeypatch.setattr(SecretStore, 'set', lambda *args: False)
    config = Config(base=tmp_path)
    config.set('assistant_harness_engine', 'off')
    conn = catalog.CatalogConnection(catalog.two_connections())
    panel = AssistantPanel(config, service=_FakeService())
    monkeypatch.setattr(panel, '_config_link', lambda: HarnessConfigLink(lambda: conn))
    try:
        panel.resize(940, 680)
        panel.show()
        panel.open_settings()
        host = panel.settings_host
        notice = host.save_notice
        w = host.ai_window()
        assert catalog.pump_until(lambda: '连不上' in w.status.text() and w.test_button.isEnabled())
        catalog.row_of(w, 'ds-b').default_button.click()
        _settle()
        assert notice.isVisible() and notice.text() == '已保存' and notice.expiry.isActive()
        original = conn.call

        def reject(method, params=None):
            if method != 'config.patch':
                return original(method, params)
            if failure == 'offline':
                raise ConnectionError('offline')
            return {'kind': 'config.patch.conflict', 'namespace': params['namespace'],
                    'currentRevision': 20, 'currentDocument': conn.document,
                    'draft': params['patch'], 'differences': []}

        if failure == 'key':
            w.api_key_edit.setText('pending-only')
            w.save_key_button.click()
            assert w.status.text() == settings_copy.MODEL_KEY_SAVE_FAILED
            assert w.save_key_button.isVisible()
        else:
            conn.call = reject
            w.base_url_edit.setText('https://mine.example.invalid/v1')
            w.base_url_edit.editingFinished.emit()
            _settle()
            assert w.base_url_edit.text() == 'https://mine.example.invalid/v1'
            assert w.rebase_button.isVisible() == (failure == 'conflict')
            assert ('没被写进去' if failure == 'conflict' else '没有保存') in w.status.text()
        assert not notice.text() and not notice.isVisible() and not notice.expiry.isActive()
        _settle()
        assert host.header.height() == 0 and w.status.isVisible()
        conn.call = original
        if failure == 'conflict':
            w.rebase_button.click()
            _settle()
            assert conn.patches()[-1]['expectedRevision'] == 20
        elif failure == 'offline':
            w.base_url_edit.editingFinished.emit()
        else:
            monkeypatch.setattr(SecretStore, 'set', lambda *args: True)
            w.save_key_button.click()
        _settle()
        assert notice.isVisible() and notice.text() == '已保存' and notice.expiry.isActive()
        assert '已保存' in w.status.text() and not w.rebase_button.isVisible()
        assert not w.save_key_button.isVisible()
    finally:
        panel.close()
        panel.deleteLater()
        _pump_deferred()
