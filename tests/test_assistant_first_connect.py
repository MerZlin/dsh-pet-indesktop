from __future__ import annotations

import copy
import json
import urllib.error
from types import SimpleNamespace

from PySide6.QtWidgets import QComboBox, QLineEdit

from pet.assistant import ai_settings_entry, settings_copy
from pet.assistant.ai_settings import AiSettingsWindow
from pet.assistant.ai_settings_client import AiSettingsClient, PAGE_MODELS, probe_connection
from pet.chat import models
from pet.config import Config
from tests.test_assistant_ai_window_entry import add_model
from tests.test_assistant_panel import _panel, _pump_deferred, app


class Connection:
    def __init__(self, document=None):
        self.document = copy.deepcopy(document or {})
        self.patches = []

    def call(self, method, params):
        if method == 'config.schema':
            return {'protocols': ['openai_chat'], 'namespaces': []}
        if method == 'config.get':
            return {'revision': 1, 'document': self.document if params['namespace'] == PAGE_MODELS else {}}
        if method == 'runtime.describe':
            return {}
        if method == 'config.patch':
            self.patches.append(copy.deepcopy(params))
            self.document.update(copy.deepcopy(params['patch']))
            return {'revision': 2, 'document': self.document, 'activation': 'next_turn'}
        raise AssertionError(method)


def test_empty_state_opens_complete_connection_form(tmp_path, monkeypatch):
    panel, service, config = _panel(tmp_path)
    settings = config.chat_settings()
    settings.active_config.model = ''
    config.set_chat_settings(settings)
    panel.refresh_status()
    secrets = {}
    monkeypatch.setattr(models.SecretStore, 'available', True)
    monkeypatch.setattr(models.SecretStore, 'set', lambda self, ref, value: secrets.setdefault(ref, value) == value)
    monkeypatch.setattr(models.SecretStore, 'get', lambda self, ref: secrets.get(ref, ''))
    connection = Connection()
    monkeypatch.setattr(panel, '_config_link', lambda: connection)
    monkeypatch.setattr(ai_settings_entry, 'extra_pages', lambda *a, **k: [])
    try:
        assert panel.empty_state.suggestions[0].title() == '先连上一个模型'
        panel.empty_state.suggestions[0].click()
        # W63：落点是**这一页**里的「模型与连接」分类（`settings_host`），不再开独立窗口。
        assert panel.current_page() == 'settings', panel.current_page()
        host = panel.settings_host
        assert host.current_category() == 'models', host.current_category()
        window = host.ai_window()
        assert isinstance(window, AiSettingsWindow), '空态应直接落到连接表单那一类'
        assert window.wait_for_idle()
        key = window.findChild(QLineEdit, 'ai-settings-api-key')
        assert key is not None and key.isEnabled() and not key.isReadOnly()
        assert window.findChild(QComboBox, 'ai-settings-provider').isEnabled()
        # B4：模型不再是一个可编辑下拉，而是列表 + 底部「添加模型」的手填兜底
        add_input = window.findChild(QLineEdit, 'ai-settings-add-model-input')
        assert add_input is not None
        assert window.model_list.empty_label.isVisibleTo(window), "空模型表要给一句灰字空态"
        key.setText('sk-first-message-test-only')
        add_model(window, 'first-model')
        assert window.model_list.models() == ['first-model']
        window.save_key_button.click()          # 密钥是页面上唯一的显式动作
        assert window.wait_for_idle()
        assert '已保存' in window.status.text()
        panel.set_input_text('你好')
        panel.send_message()
        assert service.sent and service.sent[-1][0][-1]['content'] == '你好'
        assert service.sent[-1][1].model == 'first-model'
        assert service.sent[-1][1].api_key == 'sk-first-message-test-only'
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_save_keeps_secret_only_in_keychain(tmp_path, monkeypatch):
    secrets = {}
    monkeypatch.setattr(models.SecretStore, 'set', lambda self, ref, value: secrets.setdefault(ref, value) == value)
    config = Config(base=tmp_path)
    connection = Connection()
    window = AiSettingsWindow(AiSettingsClient(connection), config=config)
    try:
        assert window.wait_for_idle()
        window.api_key_edit.setText('sk-first-connect-test-only')
        add_model(window, 'first-model')
        window.base_url_edit.setText('https://example.invalid/v1')
        window.base_url_edit.editingFinished.emit()      # 文本输入：失焦就写
        window.save_key_button.click()                    # 密钥：唯一的显式动作
        assert window.wait_for_idle()
        assert '已保存' in window.status.text()
        assert list(secrets.values()) == ['sk-first-connect-test-only']
        assert config.chat_settings().active_config.model == 'first-model'
        assert config.chat_settings().active_config.api_key == ''
        assert config.chat_settings().active_config.api_key_ref in secrets
        assert 'sk-first-connect-test-only' not in json.dumps(connection.patches)
        for path in tmp_path.rglob('*.json'):
            assert 'sk-first-connect-test-only' not in path.read_text(encoding='utf-8')
    finally:
        window.deleteLater()
        _pump_deferred()


def test_injected_probe_reports_success_and_four_distinct_failures(tmp_path, monkeypatch):
    connection = Connection()
    config = Config(base=tmp_path)
    monkeypatch.setattr(ai_settings_entry, 'extra_pages', lambda *a, **k: [])
    from PySide6.QtWidgets import QWidget
    owner = QWidget()
    window = ai_settings_entry.open_window(owner, config=config, link=connection)
    try:
        assert window.wait_for_idle()
        assert callable(window._probe), '产品入口必须注入现有探针'
        window.base_url_edit.setText('https://example.invalid/v1')
        class Response:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def read(self):
                return b'{"data":[{"id":"first-model"}]}'
        monkeypatch.setattr(models.SecretStore, 'get', lambda *a: '')
        window._probe = lambda target: probe_connection(target, opener=lambda *a, **k: Response(), inference_probe=False)
        window.test_button.click()
        from tests.test_assistant_connection_probe import pump_until

        pump_until(app, lambda: window.test_button.isEnabled())
        assert '连上了' in window.status.text()
        results = []
        for error in [urllib.error.HTTPError('https://example.invalid', 401, '', {}, None),
                      urllib.error.HTTPError('https://example.invalid', 404, '', {}, None),
                      urllib.error.URLError('unreachable'), TimeoutError()]:
            def fail(*a, error=error, **k):
                raise error
            result = probe_connection({'protocol': 'openai_chat', 'baseUrl': 'https://example.invalid'}, opener=fail)
            results.append(result)
        assert [r.kind for r in results] == ['unauthorized', 'not_found', 'unreachable', 'timeout']
        assert len({r.message for r in results}) == 4
    finally:
        ai_settings_entry.close_window(owner)
        owner.deleteLater()
        _pump_deferred()


def test_visible_model_and_switch_preserves_connection_catalog(tmp_path, monkeypatch):
    document = {'connections': [{'connectionId': 'conn:one', 'protocol': 'openai_chat',
                'baseUrl': 'https://example.invalid/v1', 'credentialRef': 'provider/one',
                'models': [{'id': 'model-a', 'facts': {'contextWindow': 64000}},
                           {'id': 'model-b', 'facts': {'contextWindow': 32000}}],
                'name': 'keep-me'}],
                'assistantModelRef': {'connectionId': 'conn:one', 'modelId': 'model-a', 'protocol': 'openai_chat'}}
    connection = Connection(document)
    panel, _, config = _panel(tmp_path)
    settings = config.chat_settings()
    settings.active_config.model = 'model-a'
    config.set_chat_settings(settings)
    monkeypatch.setattr(panel, '_config_link', lambda: connection)
    from tests.test_assistant_connection_probe import pump_until
    try:
        panel.refresh_status()
        assert 'model-a' in panel.status_text(), '模型要显示在顶栏正文'
        result = panel._command_model(SimpleNamespace(argument='model-b'))
        assert isinstance(result, str) and result
        pump_until(app, lambda: config.chat_settings().active_config.model == 'model-b'
                   and 'model-b' in panel.status_text())
        assert connection.document['assistantModelRef']['modelId'] == 'model-b'
        assert connection.document['connections'] == document['connections']
        assert connection.patches[-1]['patch'] == {'assistantModelRef': {
            'connectionId': 'conn:one', 'modelId': 'model-b', 'protocol': 'openai_chat'}}
        assert 'model-b' in panel.status_text()
    finally:
        panel.deleteLater()
        _pump_deferred()


def test_form_preserves_all_models_and_facts_when_saving(app=app):
    document = {'connections': [
        {'connectionId': 'other', 'protocol': 'openai_chat', 'baseUrl': 'https://other.invalid',
         'models': [{'id': 'other-model', 'facts': {'contextWindow': 100}}]},
        {'connectionId': 'selected', 'protocol': 'openai_chat', 'baseUrl': 'https://selected.invalid',
         'credentialRef': 'provider/selected', 'models': [
             {'id': 'a', 'facts': {'contextWindow': 64000}},
             {'id': 'b', 'facts': {'contextWindow': 32000}}]}],
        'assistantModelRef': {'connectionId': 'selected', 'modelId': 'a', 'protocol': 'openai_chat'}}
    window = AiSettingsWindow(AiSettingsClient(Connection(document)))
    try:
        assert window.wait_for_idle()
        assert window.set_default_model('b') is True
        composed = window._compose(PAGE_MODELS, document)
        assert composed['connections'] == document['connections']
        assert composed['assistantModelRef']['modelId'] == 'b'
        add_model(window, 'c')
        assert window.wait_for_idle()
        assert window.model_list.models() == ['a', 'b', 'c']
        composed = window._compose(PAGE_MODELS, document)
        assert composed['connections'][1]['models'][:2] == document['connections'][1]['models']
        assert composed['connections'][0] == document['connections'][0]
    finally:
        window.deleteLater()
        _pump_deferred()


def test_unavailable_keychain_refuses_to_write_without_plaintext_fallback(
        tmp_path, monkeypatch):
    monkeypatch.setattr(models.SecretStore, 'set', lambda *a: False)
    connection = Connection()
    window = AiSettingsWindow(AiSettingsClient(connection), config=Config(base=tmp_path))
    try:
        assert window.wait_for_idle()
        add_model(window, 'a')                  # 这一笔当场写盘（与密钥无关）
        assert window.wait_for_idle()
        written = list(connection.patches)
        window.api_key_edit.setText('sk-must-not-fallback')
        window.save_key_button.click()
        # 这句的单一出处是 `settings_copy.MODEL_KEY_SAVE_FAILED`：断言引用常量，不抄字面量。
        assert settings_copy.MODEL_KEY_SAVE_FAILED in window.status.text()
        assert connection.patches == written, (
            '钥匙串写不进去时文档也一个字节都不许写（否则会留下一个指向空凭据的引用）')
        # 密钥还留在框里：没交出去的东西不许被清掉
        assert window.api_key_edit.text() == 'sk-must-not-fallback'
    finally:
        window.deleteLater()
        _pump_deferred()


def test_real_loopback_probe_sends_key_and_model_switch_rejects_unknown(tmp_path, monkeypatch):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get('Authorization')))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"local-model"}]}')
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        result = ai_settings_entry.connection_probe({
            'protocol': 'openai_chat', 'baseUrl': f'http://127.0.0.1:{server.server_port}/v1',
            'apiKey': 'sk-loopback-test-only'})
        assert result.ok and result.models == ['local-model']
        assert seen == [('/v1/models', 'Bearer sk-loopback-test-only')]
        assert probe_connection({'protocol': 'openai_chat', 'baseUrl': ''}).kind == 'bad_url'
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    panel, _, _ = _panel(tmp_path)
    connection = Connection()
    monkeypatch.setattr(panel, '_config_link', lambda: connection)
    from tests.test_assistant_connection_probe import pump_until
    try:
        panel._command_model(SimpleNamespace(argument='unknown'))
        pump_until(app, lambda: '没有登记' in panel.state_label.text())
        assert connection.patches == []
        panel._command_model(SimpleNamespace(argument=''))
        pump_until(app, lambda: '当前模型' in panel.state_label.text())
        assert connection.patches == []
    finally:
        panel.deleteLater()
        _pump_deferred()

def test_probe_result_ignores_connection_switch(tmp_path, monkeypatch):
    """探测请求若开始连接与完成连接不一致，不应合并模型并应明确提示。"""
    from types import SimpleNamespace
    import time
    import threading

    initial_doc = {
        "connections": [
            {
                "connectionId": "conn:one",
                "protocol": "openai_chat",
                "baseUrl": "https://api.deepseek.com/v1",
                "models": [{"id": "model-a", "facts": {}}],
            },
            {
                "connectionId": "conn:two",
                "protocol": "openai_chat",
                "baseUrl": "https://api.anthropic.com/v1",
                "models": [{"id": "model-b", "facts": {}}],
            },
        ],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "model-a", "protocol": "openai_chat"},
    }
    config = Config(base=tmp_path)
    connection = Connection(initial_doc)
    window = AiSettingsWindow(AiSettingsClient(connection), config=config)
    try:
        assert window.wait_for_idle()
        window.reload()
        assert window.wait_for_idle()

        original_conn_id = window._connection_id
        window._probe_connection_id = original_conn_id
        window._connection_id = "conn:two"

        mock_result = SimpleNamespace(
            ok=True,
            models=["new-model-1", "new-model-2"],
            message="探测成功",
            kind="full"
        )

        window._probe_result(mock_result)

        assert "本次探测结果将被忽略" in window.status.text()
        models = window.model_list.models()
        assert "new-model-1" not in models
        assert "new-model-2" not in models
    finally:
        window.deleteLater()
        _pump_deferred()

# ------------------------------- 切换模型要把新模型声明的窗口/输出上限带过去（Astra P2）
def _mirror_document(model_id, facts):
    return {'connections': [{'connectionId': 'conn:one', 'protocol': 'openai_chat',
                            'baseUrl': 'https://example.invalid/v1',
                            'credentialRef': 'provider/one',
                            'models': [{'id': model_id, 'facts': facts}]}],
            'assistantModelRef': {'connectionId': 'conn:one', 'modelId': model_id,
                                  'protocol': 'openai_chat'}}


def _provider(config):
    return config.chat_settings().active_config


def _limit_args(config):
    from pet.assistant import harness_session as session_mod

    args, _env, _refusal = session_mod.provider_cli_detail(config)
    found = {}
    for flag in ("--context-window", "--max-output-tokens"):
        if flag in args:
            found[flag] = args[args.index(flag) + 1]
    return found


def test_switching_models_carries_the_new_models_declared_limits(tmp_path):
    """A→B 之后必须是 B 的窗口/输出上限，而不是继续沿用 A 的（静态审查确认的真实缺口）。"""
    config = Config(base=tmp_path)
    ai_settings_entry.mirror_provider(config, _mirror_document(
        'model-a', {'contextWindow': {'value': 64000}, 'maxOutputTokens': 4096}))
    assert (_provider(config).context_window, _provider(config).max_output_tokens) == (64000, 4096)
    assert _limit_args(config) == {'--context-window': '64000', '--max-output-tokens': '4096'}

    ai_settings_entry.mirror_provider(config, _mirror_document(
        'model-b', {'contextWindow': 32000, 'maxOutputTokens': {'value': 2048}}))
    reread = Config(base=tmp_path)          # 落盘之后重新读
    provider = reread.chat_settings().active_config
    assert provider.model == 'model-b'
    assert (provider.context_window, provider.max_output_tokens) == (32000, 2048), (
        "切换模型没有把新模型声明的窗口/输出上限同步过来（沿用了 A 的数值）")
    assert _limit_args(reread) == {'--context-window': '32000', '--max-output-tokens': '2048'}


def test_switching_to_an_undeclared_model_clears_the_previous_numbers(tmp_path):
    """B 没声明窗口/输出上限时必须**清掉**旧模型的数值，不许继承。"""
    config = Config(base=tmp_path)
    ai_settings_entry.mirror_provider(config, _mirror_document(
        'model-a', {'contextWindow': 64000, 'maxOutputTokens': 4096}))
    ai_settings_entry.mirror_provider(config, _mirror_document('model-nothing', {}))
    provider = Config(base=tmp_path).chat_settings().active_config
    assert provider.model == 'model-nothing'
    assert provider.context_window is None, provider.context_window
    assert provider.max_output_tokens is None, provider.max_output_tokens
    assert _limit_args(config) == {}, "未声明的模型仍然带着旧模型的 --context-window"


def test_broken_limit_values_become_none_not_zero(tmp_path):
    """bool / 非数字 / 缺字段一律 None（0 与"未声明"是两件事）。"""
    config = Config(base=tmp_path)
    ai_settings_entry.mirror_provider(config, _mirror_document(
        'model-broken', {'contextWindow': True, 'maxOutputTokens': 'abc'}))
    provider = _provider(config)
    assert provider.context_window is None, provider.context_window
    assert provider.max_output_tokens is None, provider.max_output_tokens

    ai_settings_entry.mirror_provider(config, _mirror_document(
        'model-broken-2', {'contextWindow': {'value': 'x'}, 'maxOutputTokens': {'value': 0}}))
    provider = _provider(config)
    assert provider.context_window is None and provider.max_output_tokens is None


def test_mirroring_leaves_the_users_preference_and_the_key_alone(tmp_path):
    """`max_tokens`（用户偏好）与凭据引用不因为换模型而变；明文 key 仍然清空。

    2026-11-30（设置瘦身第一批）：Temperature 不再是偏好，温度是产品固定值
    （`models.CHAT_TEMPERATURE`）。所以这条只守 `max_tokens` 那一项——温度换成
    "读侧恒等于产品值"的判据（见 `test_chat_thinking_web_search`）。
    """
    config = Config(base=tmp_path)
    settings = config.chat_settings()
    settings.active_config.max_tokens = 1234
    settings.active_config.temperature = 0.3     # 盘上写旧值，读侧不该再照它走
    config.set_chat_settings(settings)
    assert config.save() is True

    ai_settings_entry.mirror_provider(config, _mirror_document(
        'model-b', {'contextWindow': 32000, 'maxOutputTokens': 2048}))
    provider = _provider(config)
    assert provider.max_tokens == 1234, "用户偏好被换模型改掉了"
    assert provider.temperature == models.CHAT_TEMPERATURE == 0.7, (
        "温度是产品固定值：盘上写着 0.3 也不照它走")
    assert provider.api_key_ref == 'provider/one'
    assert provider.api_key == "", "明文 key 不许留在配置里"


# ------------------------- 探测绑定：A 的结果不能回填/写入切换后的 B（P1-04）
class _GatedProbeConnection(Connection):
    """在 Connection 上给 config.patch 加第一笔门闸（记录每次 patch 的线程）。"""

    def __init__(self, document=None):
        super().__init__(document)
        self.revision = 3
        self.first_patch_arrived = __import__('threading').Event()
        self.first_patch_release = __import__('threading').Event()
        self._held = False
        self.calls = []

    def call(self, method, params):
        import threading
        from PySide6.QtCore import QThread
        self.calls.append((method, copy.deepcopy(params or {}), QThread.currentThread() == app.thread(),
                           threading.get_ident()))
        if method == 'config.schema':
            return {'protocols': ['openai_chat', 'anthropic_messages'], 'namespaces': []}
        if method == 'config.get':
            return {'revision': self.revision,
                    'document': copy.deepcopy(self.document) if params['namespace'] == PAGE_MODELS else {}}
        if method == 'runtime.describe':
            return {}
        if method == 'config.patch':
            if not self._held:
                self._held = True
                self.first_patch_arrived.set()
                self.first_patch_release.wait(5)
            self.patches.append(copy.deepcopy(params))
            self.document = copy.deepcopy(params['patch'])
            self.revision += 1
            return {'kind': 'config.patch.committed', 'namespace': params['namespace'],
                    'revision': self.revision, 'document': copy.deepcopy(self.document),
                    'activation': 'next_turn'}
        raise AssertionError(method)


def _ab_document():
    return {
        'connections': [
            {'connectionId': 'conn:a', 'protocol': 'openai_chat',
             'baseUrl': 'https://a.example.invalid/v1', 'credentialRef': 'provider/a',
             'models': [{'id': 'a-model', 'facts': {}}]},
            {'connectionId': 'conn:b', 'protocol': 'openai_chat',
             'baseUrl': 'https://b.example.invalid/v1', 'credentialRef': 'provider/b',
             'models': [{'id': 'b-model', 'facts': {}}]},
        ],
        'assistantModelRef': {'connectionId': 'conn:a', 'modelId': 'a-model',
                              'protocol': 'openai_chat'},
    }


def test_probe_receipt_cannot_backfill_a_url_into_switched_b(tmp_path):
    """A 的探测合并写盘在途时切到 B：A 的回执不能把 A 的地址/协议写进 B 的表单或第二笔补丁。"""
    from pet.assistant.ai_settings_client import ProbeResult
    from pet.config import Config

    connection = _GatedProbeConnection(_ab_document())
    window = AiSettingsWindow(AiSettingsClient(connection), config=Config(base=tmp_path / 'cfg'))
    try:
        assert window.wait_for_idle()

        def probe(target):
            return ProbeResult(True, 'list_only', '连上了', ['new-a'], [],
                               protocol='anthropic_messages',
                               base_url='https://a.example.invalid/v1',
                               tried=('openai_chat', 'anthropic_messages'))

        window._probe = probe
        window.show()
        window.model_list.fetch_button.click()
        from tests.test_assistant_connection_probe import pump_until
        pump_until(app, lambda: connection.first_patch_arrived.is_set())
        assert connection.first_patch_arrived.is_set(), \
            'probe merge did not start its CAS write'
        assert window._connection_id == 'conn:a'
        assert connection.calls
        index = window.connection_combo.findData('conn:b')
        assert index >= 0
        window.connection_combo.setCurrentIndex(index)
        window.connection_combo.activated.emit(index)
        assert window._connection_id == 'conn:b'
        assert window.base_url_edit.text() == 'https://b.example.invalid/v1'
        window.base_url_edit.setText('https://b-edited.example.invalid/v1')
        window.base_url_edit.editingFinished.emit()
        assert window.base_url_edit.text() == 'https://b-edited.example.invalid/v1'
        connection.first_patch_release.set()
        assert window.wait_for_idle()
        assert len(connection.patches) == 2, connection.patches
        second = connection.patches[1]['patch']
        b_row = next(row for row in second['connections']
                     if row['connectionId'] == 'conn:b')
        assert b_row['baseUrl'] == 'https://b-edited.example.invalid/v1', b_row
        assert b_row['protocol'] == 'openai_chat', b_row
        a_row = next(row for row in second['connections']
                     if row['connectionId'] == 'conn:a')
        assert a_row['protocol'] == 'anthropic_messages', a_row
        b_saved = next(row for row in connection.document['connections']
                       if row['connectionId'] == 'conn:b')
        assert b_saved['baseUrl'] == 'https://b-edited.example.invalid/v1', b_saved
        assert b_saved['protocol'] == 'openai_chat', b_saved
        assert window._connection_id == 'conn:b'
        assert window.base_url_edit.text() == 'https://b-edited.example.invalid/v1'
    finally:
        connection.first_patch_release.set()
        window.deleteLater()
        _pump_deferred()


def test_probe_result_without_binding_is_rejected(tmp_path):
    """没有探测票据的回执不能 fail-open 成成功：不改地址、不合并模型、不写盘。"""
    import threading
    from pet.assistant.ai_settings_client import ProbeResult

    connection = Connection({
        'connections': [{'connectionId': 'conn:a', 'protocol': 'openai_chat',
                         'baseUrl': 'https://a.example.invalid/v1',
                         'models': [{'id': 'a-model', 'facts': {}}]}],
        'assistantModelRef': {'connectionId': 'conn:a', 'modelId': 'a-model',
                              'protocol': 'openai_chat'},
    })
    window = AiSettingsWindow(AiSettingsClient(connection), config=Config(base=tmp_path / 'cfg'))
    try:
        assert window.wait_for_idle()
        before = len(connection.patches)
        window._probe_binding = None
        result = ProbeResult(True, 'list_only', '连上了', ['unbound-model'], [],
                             protocol='anthropic_messages',
                             base_url='https://other.example.invalid/v1',
                             tried=('openai_chat',))
        window._probe_result(result)
        assert '本次探测结果将被忽略' in window.status.text()
        assert window.base_url_edit.text() == 'https://a.example.invalid/v1'
        assert window.model_list.models() == ['a-model']
        assert len(connection.patches) == before
        assert connection.document['connections'][0]['baseUrl'] == 'https://a.example.invalid/v1'
    finally:
        window.deleteLater()
        _pump_deferred()


def test_probe_result_after_reload_is_rejected_and_keeps_saved_endpoint(tmp_path):
    """重读会撤销旧探测票据：旧端点 A 的回执不得覆盖已保存的 B。"""
    import threading
    from pet.assistant.ai_settings_client import ProbeResult
    from pet.config import Config
    from tests.test_assistant_connection_probe import pump_until

    class ReloadProbeConnection(Connection):
        def __init__(self, document=None):
            super().__init__(document)
            self.revision = 3
            self.read_count = 0
            self.reload_arrived = threading.Event()
            self.reload_release = threading.Event()

        def call(self, method, params):
            if method == 'config.get':
                if params['namespace'] == PAGE_MODELS:
                    self.read_count += 1
                    if self.read_count >= 2:
                        self.reload_arrived.set()
                        self.reload_release.wait(5)
                return {'revision': self.revision,
                        'document': copy.deepcopy(self.document)
                        if params['namespace'] == PAGE_MODELS else {}}
            if method == 'config.patch':
                self.patches.append(copy.deepcopy(params))
                self.document = copy.deepcopy(params['patch'])
                self.revision += 1
                return {'kind': 'config.patch.committed',
                        'namespace': params['namespace'],
                        'revision': self.revision,
                        'document': copy.deepcopy(self.document),
                        'activation': 'next_turn'}
            return super().call(method, params)

    connection = ReloadProbeConnection({
        'connections': [{'connectionId': 'conn:a', 'protocol': 'openai_chat',
                         'baseUrl': 'https://a.example.invalid/v1',
                         'models': [{'id': 'a-model', 'facts': {}}]}],
        'assistantModelRef': {'connectionId': 'conn:a', 'modelId': 'a-model',
                              'protocol': 'openai_chat'},
    })
    window = AiSettingsWindow(AiSettingsClient(connection), config=Config(base=tmp_path / 'cfg'))
    entered = threading.Event()
    release = threading.Event()
    try:
        assert window.wait_for_idle()
        window.show()

        def probe(target):
            entered.set()
            release.wait(5)
            return ProbeResult(True, 'list_only', '连上了', ['stale-model'], [],
                               protocol='openai_chat',
                               base_url='https://a.example.invalid/v1',
                               tried=('openai_chat',))

        window._probe = probe
        window._start_probe(purpose='fetch', inference=False)
        pump_until(app, entered.is_set)
        window.base_url_edit.setText('https://b.example.invalid/v1')
        window.base_url_edit.editingFinished.emit()
        pump_until(app, lambda: len(connection.patches) == 1)
        pump_until(app, lambda: not window._writer.is_busy())
        assert connection.document['connections'][0]['baseUrl'] == 'https://b.example.invalid/v1'

        window.reload()
        pump_until(app, connection.reload_arrived.is_set)
        connection.reload_release.set()
        pump_until(app, lambda: not window._inflight_jobs
                          and not window._load_pending)
        assert window.base_url_edit.text() == 'https://b.example.invalid/v1'

        release.set()
        pump_until(app, lambda: window._probe_thread is None)
        pump_until(app, lambda: not window._writer.is_busy())
        assert '本次探测结果将被忽略' in window.status.text()
        assert len(connection.patches) == 1, connection.patches
        row = connection.document['connections'][0]
        assert row['baseUrl'] == 'https://b.example.invalid/v1', row
        assert [item['id'] for item in row['models']] == ['a-model'], row
        assert window.base_url_edit.text() == 'https://b.example.invalid/v1'
        assert window.model_list.models() == ['a-model']
        provider = Config(base=tmp_path / 'cfg').chat_settings().active_config
        assert provider.base_url == 'https://b.example.invalid/v1'
    finally:
        release.set()
        connection.reload_release.set()
        window.close()
        window.deleteLater()
        _pump_deferred()


def test_probe_result_is_ignored_when_endpoint_changes_while_probe_is_in_flight(tmp_path):
    """同一连接探测期间改地址：旧探测结果不能把旧模型合并到新端点上。"""
    import threading
    from pet.assistant.ai_settings_client import ProbeResult
    from tests.test_assistant_connection_probe import pump_until

    connection = _GatedProbeConnection(_ab_document())
    connection._held = True
    window = AiSettingsWindow(AiSettingsClient(connection), config=Config(base=tmp_path / 'cfg'))
    entered = threading.Event()
    release = threading.Event()
    try:
        assert window.wait_for_idle()
        window.show()

        def probe(target):
            entered.set()
            release.wait(5)
            return ProbeResult(True, 'list_only', '连上了', ['stale-model'], [],
                               protocol='openai_chat',
                               base_url='https://a.example.invalid/v1',
                               tried=('openai_chat',))

        window._probe = probe
        window._start_probe(purpose='fetch', inference=False)
        pump_until(app, entered.is_set)
        assert entered.is_set()
        window.base_url_edit.setText('https://new-endpoint.invalid/v1')
        window.base_url_edit.editingFinished.emit()
        release.set()
        pump_until(app, lambda: window._probe_thread is None)
        assert window._probe_thread is None
        assert window.wait_for_idle()
        saved = next(row for row in connection.document['connections']
                     if row['connectionId'] == 'conn:a')
        assert 'stale-model' not in [row['id'] for row in saved['models']], saved
        assert window.base_url_edit.text() == 'https://new-endpoint.invalid/v1'
        assert connection.document['connections'][0]['baseUrl'] == (
            'https://new-endpoint.invalid/v1')
    finally:
        release.set()
        window.close()
        window.deleteLater()
        _pump_deferred()
