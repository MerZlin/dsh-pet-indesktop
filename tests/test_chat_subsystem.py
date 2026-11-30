from __future__ import annotations

import json
import ssl
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from pet import http_util
from pet.chat.models import ChatMessage, ChatSettings, ProviderConfig
from pet.chat.prompt import PromptBuilder, load_character_prompt
from pet.chat.providers import (
    ProviderError,
    SSEParser,
    _is_cert_verify_error,
    _make_ssl_context,
    normalize_chat_endpoint,
)
from pet.chat.session_store import SessionStore
from pet.window import _squash_geometry


def test_provider_endpoint_normalization():
    assert normalize_chat_endpoint("https://api.example.com") == "https://api.example.com/v1/chat/completions"
    assert normalize_chat_endpoint("https://api.example.com/v1/") == "https://api.example.com/v1/chat/completions"
    assert normalize_chat_endpoint("https://api.example.com/v1/chat/completions/") == "https://api.example.com/v1/chat/completions"


def test_sse_parser_handles_fragmented_events_and_done():
    parser = SSEParser()
    first = parser.feed(b'data: {"choices":[{"delta":{"content":"he')
    second = parser.feed(b'llo"}}]}\n\ndata: {"choices":[{"delta":{"content":"!"}}]}\n\n')
    third = parser.feed(b'data: [DONE]\n\n')
    assert first == []
    assert second == ['hello', '!']
    assert third == []
    assert parser.done is True


def test_sse_parser_ignores_keep_alive_and_empty_choices():
    parser = SSEParser()
    assert parser.feed(b': keep-alive\n\n') == []
    assert parser.feed(b'data: {"choices":[]}\n\n') == []


def test_sse_parser_empty_data_keepalive_and_buffer_cap():
    """审查修复回归：空 data: 心跳行不解析不中止（DS-L20）；缓冲超 1MB 抛错（GLM-M5）。"""
    parser = SSEParser()
    # 空 data 行（部分 OpenAI 兼容服务的心跳）+ 正常内容混排：只取内容
    out = parser.feed(b'data:\n\ndata: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: \n\n')
    assert out == ['ok']
    # 缓冲无界增长防护：超过 1MB 未分隔数据 → ProviderError
    with pytest.raises(ProviderError):
        parser.feed(b'x' * (1024 * 1024 + 1))


def test_prompt_priority_and_limits(tmp_path: Path):
    character_dir = tmp_path / "assets" / "characters" / "cat"
    character_dir.mkdir(parents=True)
    (character_dir / "manifest.json").write_text(
        json.dumps({"chat": {"system_prompt": "manifest", "theme_color": "#abc"}}, ensure_ascii=False),
        encoding="utf-8",
    )
    settings = ChatSettings(
        default_system_prompt="global",
        history_message_limit=2,
        history_char_limit=20,
    )
    history = [
        ChatMessage("user", "old"),
        ChatMessage("assistant", "older"),
        ChatMessage("user", "new"),
    ]
    builder = PromptBuilder(tmp_path / "assets" / "characters")
    messages = builder.build_messages(settings, "cat", history, "question", role_prompt="override")
    assert messages[0]["role"] == "system"
    system = messages[0]["content"]
    assert system.startswith("override\n\n【历史降级摘要（确定性、非模型生成）】")
    assert system.split("\n\n")[-1].startswith("【时间信息】")
    assert messages[-1] == {"role": "user", "content": "question"}
    assert len(messages) <= 4


def test_character_prompt_load(tmp_path: Path):
    root = tmp_path / "characters" / "cat"
    root.mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps({"chat": {"system_prompt": "hello"}}), encoding="utf-8")
    assert load_character_prompt(tmp_path / "characters", "cat") == "hello"
    assert load_character_prompt(tmp_path / "characters", "missing") == ""


def test_session_store_atomic_roundtrip_and_corruption(tmp_path: Path):
    store = SessionStore(tmp_path)
    session = store.create("cat", "provider", "system")
    session.messages.append(ChatMessage("user", "hi"))
    store.save(session)
    loaded = store.load(session.session_id)
    assert loaded is not None
    assert loaded.messages[0].content == "hi"
    loaded_path = tmp_path / "sessions" / "cat" / f"{session.session_id}.json"
    # 异步写盘（B8）：直接 poke 磁盘路径前先确保已落盘
    assert store.flush()
    loaded_path.write_text("{bad", encoding="utf-8")
    recovered = store.load(session.session_id)
    assert recovered is None
    assert list(loaded_path.parent.glob("*.corrupt-*.json"))


def test_provider_error_is_safe():
    error = ProviderError("bad", status=401)
    assert "401" in str(error)
    assert "api_key" not in str(error).lower()

def test_config_v4_migrates_legacy_chat_fields(tmp_path: Path, monkeypatch):
    from pet.config import Config

    # 隔离的内存假 keyring：哨兵写入后从同一引用读回并传到 provider 配置解析。
    class _FakeStore:
        shared = {}

        def __init__(self, *args, **kwargs):
            pass

        def get(self, ref):
            return self.shared.get(ref, "") if ref else ""

        def set(self, ref, value):
            self.shared[ref] = value
            return True

    _FakeStore.shared = {}
    monkeypatch.setattr("pet.chat.models.SecretStore", _FakeStore)

    root = tmp_path / "appdata"
    cfg_dir = root / "dsh-pet-standalone"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(json.dumps({
        "version": 2,
        "chat_enabled": True,
        "chat_api_url": "https://deepseek.example/v1/",
        "chat_api_key": "secret-value",
        "chat_model": "deepseek-chat",
        "chat_system_prompt": "legacy prompt",
    }), encoding="utf-8")
    cfg = Config(root)
    settings = cfg.chat_settings()
    assert settings.default_system_prompt == "legacy prompt"
    assert settings.active_config.base_url == "https://deepseek.example/v1/"
    assert settings.active_config.model == "deepseek-chat"
    # 明文 key 已迁移进 keyring：内存 api_key 置空，经 keyring 优先序仍可解析
    assert settings.active_config.api_key == ""
    assert _FakeStore.shared["provider/openai-main"] == "secret-value"
    assert cfg.resolve_api_key(settings.active_config) == "secret-value"
    assert settings.active_config.api_key_ref == "provider/openai-main"
    cfg.save()
    assert json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))["version"] == 4


def test_chat_window_offscreen_smoke(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from pet.config import Config
    from pet.chat.widgets import ChatWindow
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window._add("user", "hello")
    window._add("assistant", "hi")
    assert window.title.text().startswith("新会话")
    window.close()
    app.processEvents()

def test_chat_window_has_playful_shell_and_session_controls(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.config import Config
    from pet.chat.widgets import ChatWindow

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert window.minimumWidth() >= 520
    assert window.minimumHeight() >= 480
    assert window.phone_shell.objectName() == "phone-shell"
    assert window.title_bar.objectName() == "chat-main-header"
    assert window.session_combo.count() >= 1
    assert window.new_session_button.objectName() == "new-conversation-button"
    assert window.delete_session_button.objectName() == "delete-session-button"
    assert window.clear_button.objectName() == "clear-session-button"
    assert window.composer.objectName() == "chat-composer"
    assert window.send.objectName() == "send-button"
    window.close()
    app.processEvents()


def test_message_bubble_exposes_body_and_state():
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import MessageBubble

    app = QApplication.instance() or QApplication([])
    bubble = MessageBubble("assistant", "hello", character_id="shenshen")
    assert bubble.objectName() == "message-bubble"
    assert bubble.content == "hello"
    assert bubble.state == "normal"
    bubble.set_state("streaming")
    assert bubble.property("state") == "streaming"
    bubble.set_content("updated")
    assert bubble.content == "updated"


def test_message_bubble_leaves_no_parentless_widget_behind():
    """4.4.1：现代气泡不得留无父控件。

    早期实现构造时建了 avatar / meta 两个 QLabel，既不入布局也没有父控件——
    每个气泡留两个隐藏顶层 QLabel，关窗后仍存活到下次开窗。这里同时钉住
    「属性不复存在」与「构造后顶层窗集合不变」两条不变量。
    """
    from PySide6.QtWidgets import QApplication, QWidget

    from pet.chat.widgets import MessageBubble

    app = QApplication.instance() or QApplication([])
    before = set(QApplication.topLevelWidgets())
    bubbles = [MessageBubble(role, "hi", "shenshen") for role in ("user", "assistant")]
    leaked = set(QApplication.topLevelWidgets()) - before - set(bubbles)
    assert leaked == set()
    for bubble in bubbles:
        assert not hasattr(bubble, "avatar")
        assert not hasattr(bubble, "meta")
        children = bubble.findChildren(QWidget)
        assert children
        assert all(child.parent() is not None for child in children), [
            child.objectName() for child in children if child.parent() is None
        ]
    app.processEvents()


def test_session_sidebar_uses_readable_deepseek_style_list(tmp_path: Path):
    from PySide6.QtWidgets import QApplication, QListWidget
    from pet.config import Config
    from pet.chat.widgets import ChatWindow

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert isinstance(window.session_list, QListWidget)
    assert window.session_list.objectName() == "session-list"
    assert window.session_list.count() >= 1
    assert "QListWidget#session-list" in window.styleSheet()
    window.close()


def test_chat_window_uses_visible_pet_bounds_for_side_placement(tmp_path: Path):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication, QWidget
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    pet = QWidget()
    pet.setGeometry(0, 0, 220, 160)
    visible_rect = QRect(36, 24, 72, 112)
    pet.visible_content_rect = lambda: visible_rect
    window = ChatWindow(Config(tmp_path), "shenshen", pet_window=pet)
    window.show()
    app.processEvents()
    window.position_near_pet(pet, gap=10)
    work_area = app.primaryScreen().availableGeometry()
    assert window.x() >= work_area.left()
    assert window.y() >= work_area.top()
    right_x = visible_rect.right() + 10 + 1
    left_x = visible_rect.left() - 10 - window.width()
    if right_x + window.width() <= work_area.right() + 1:
        assert window.x() == right_x
    elif left_x >= work_area.left():
        assert window.x() == left_x
    else:
        assert window.x() == work_area.left()
    assert window.phone_shell.objectName() == "phone-shell"
    window.close()
    pet.close()
    app.processEvents()


def test_chat_window_moves_to_left_of_pet_at_right_screen_edge(tmp_path: Path):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication, QWidget
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    work_area = app.primaryScreen().availableGeometry()
    pet = QWidget()
    pet.setGeometry(work_area.right() - 140, work_area.top() + 80, 120, 140)
    visible_rect = QRect(work_area.right() - 100, work_area.top() + 100, 80, 100)
    pet.visible_content_rect = lambda: visible_rect
    window = ChatWindow(Config(tmp_path), "shenshen", pet_window=pet)
    window.show()
    app.processEvents()
    window.position_near_pet(pet, gap=10)

    left_x = visible_rect.left() - 10 - window.width()
    if left_x >= work_area.left():
        assert window.x() + window.width() <= visible_rect.left()
    else:
        assert window.x() == work_area.left()
    assert window.y() >= work_area.top()
    window.close()
    pet.close()
    app.processEvents()


def test_pet_window_visible_content_rect_uses_alpha_mask():
    from PySide6.QtCore import QPoint, QRect, QSize
    from PySide6.QtGui import QRegion
    from PySide6.QtWidgets import QApplication
    from pet.window import PetWindow

    class FakePet:
        def frameGeometry(self):
            return QRect(100, 200, 220, 160)

        def character_local_region(self):
            # 无角色轮廓缓存（_mask_bounds 为空）→ 回退 mask 分支
            return QRect()

        def mask(self):
            return QRegion(QRect(36, 24, 72, 112))

    app = QApplication.instance() or QApplication([])
    assert PetWindow.visible_content_rect(FakePet()) == QRect(QPoint(136, 224), QSize(72, 112))
    app.processEvents()


def test_pet_window_bubble_anchor_prefers_stable_collision_bounds():
    """气泡锚点优先用碰撞稳定边界：同一段动画内恒定，不随单帧轮廓晃动。

    回归：气泡锚点曾取当前帧 alpha 轮廓（_mask_bounds），待机动画每帧
    包围盒小幅晃动 → 歌词气泡每秒重放就跟着每秒跳一次（实机探针实测
    鱼静止时气泡每秒 ±10px 抖动、偶发 40px 候选位跳变）。
    """
    from PySide6.QtCore import QPoint, QRect, QSize

    from pet import window_placement

    class FakePet:
        _collision_local_bounds = QRect(10, 20, 100, 150)

        def frameGeometry(self):
            return QRect(300, 200, 544, 332)

        def visible_content_rect(self):
            raise AssertionError("有稳定边界时不应回退到当前帧轮廓")

    assert window_placement.bubble_anchor_rect(FakePet()) == QRect(QPoint(310, 220), QSize(100, 150))


def test_pet_window_bubble_anchor_falls_back_without_collision_bounds():
    """碰撞边界还没算出来（启动首帧）时回退当前帧轮廓，不许崩。"""
    from PySide6.QtCore import QRect

    from pet import window_placement

    class FakePet:
        _collision_local_bounds = None

        def frameGeometry(self):
            return QRect(300, 200, 544, 332)

        def visible_content_rect(self):
            return QRect(136, 224, 72, 112)

    assert window_placement.bubble_anchor_rect(FakePet()) == QRect(136, 224, 72, 112)


def test_streaming_scroll_only_follows_when_already_near_bottom(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    bar = window.scroll.verticalScrollBar()
    bar.setRange(0, 100)
    bar.setValue(100)
    assert window._is_near_bottom() is True
    bar.setValue(0)
    assert window._is_near_bottom() is False
    window.close()
    app.processEvents()


def test_ai_settings_is_modeless_so_pet_can_still_move(tmp_path: Path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from pet.app import AppShell
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    owner = AppShell(app, Config(tmp_path))
    # 设置对话框/气泡为每窗状态，经 AppShell 路由到唯一的 PetInstance（批5.1）
    owner.instance.open_chat_settings()
    dialog = owner.instance.chat_settings_dialog
    assert dialog is not None
    assert dialog.isModal() is False
    assert dialog.windowModality() == Qt.WindowModality.NonModal
    dialog.reject()
    app.processEvents()
    assert owner.instance.chat_settings_dialog is None


def test_present_dialog_defers_until_popup_menu_closes(tmp_path: Path, monkeypatch):
    """菜单跟踪会话期间触发的设置弹窗应延迟到菜单关闭后再显示。

    回归 macOS 右键菜单首次点击「AI 设置/桌宠设置」无反应的问题：
    原生 NSMenu 跟踪会话中新建窗口的 show/activate 会被 AppKit 抑制。
    """
    import time

    import pet.app as app_mod
    from PySide6.QtWidgets import QApplication, QDialog
    from pet.app import AppShell
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    owner = AppShell(app, Config(tmp_path))
    state = {"popup": True}

    class FakeQApp:
        @staticmethod
        def activePopupWidget():
            return object() if state["popup"] else None

    monkeypatch.setattr(app_mod, "QApplication", FakeQApp)
    dialog = QDialog()
    owner.instance._present_dialog(dialog)
    app.processEvents()
    assert not dialog.isVisible(), "菜单仍打开时不应立即显示窗口"
    state["popup"] = False
    deadline = time.time() + 3
    while not dialog.isVisible() and time.time() < deadline:
        app.processEvents()
        time.sleep(0.02)
    assert dialog.isVisible(), "菜单关闭后窗口应自动显示"
    dialog.close()
    app.processEvents()


def test_heavy_chat_creation_is_deferred_until_context_menu_closes(tmp_path: Path, monkeypatch):
    import time

    import pet.app as app_mod
    from PySide6.QtWidgets import QApplication
    from pet.app import AppShell
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    owner = AppShell(app, Config(tmp_path))
    state = {"popup": True}
    calls = []

    class FakeQApp:
        @staticmethod
        def activePopupWidget():
            return object() if state["popup"] else None

    monkeypatch.setattr(app_mod, "QApplication", FakeQApp)
    assert owner.instance._defer_while_popup_active("modern-chat", lambda: calls.append("create")) is True
    assert calls == []
    state["popup"] = False
    deadline = time.time() + 1
    while not calls and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert calls == ["create"]


def test_chat_window_session_switch_and_character_refresh(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.config import Config
    from pet.chat.widgets import ChatWindow

    app = QApplication.instance() or QApplication([])
    config = Config(tmp_path)
    window = ChatWindow(config, "shenshen")
    first_id = window.session.session_id
    window.new_session()
    assert window.session.session_id != first_id
    assert window.session_combo.count() >= 2
    window.select_session(first_id)
    assert window.session.session_id == first_id
    window.switch_character("another-character")
    assert window.character_id == "another-character"
    assert window.avatar_label.text() == "A"
    assert window.message_stack.currentWidget() is window.empty_page
    window.close()
    app.processEvents()


def test_squash_geometry_uses_logical_frame_size_at_high_dpi():
    # DPR=2 的 QPixmap 物理尺寸不能直接拿来当 QWidget 逻辑绘制尺寸。
    # Q 弹中间帧应与 DPR 无关，并保持脚底在窗口底线。
    logical = _squash_geometry(
        window_width=640,
        window_height=390,
        frame_width=640,
        frame_height=360,
        progress=0.5,
    )
    physical_mistake = _squash_geometry(
        window_width=640,
        window_height=390,
        frame_width=1280,
        frame_height=720,
        progress=0.5,
    )
    assert logical == (-32, 84, 704, 306)
    assert physical_mistake != logical
    assert logical[1] + logical[3] == 390


def test_follow_pet_option_registers_and_unregisters_position_listener(tmp_path: Path):
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    class FakePet:
        def __init__(self):
            self.listeners = []

        def add_position_listener(self, listener):
            self.listeners.append(listener)

        def remove_position_listener(self, listener):
            if listener in self.listeners:
                self.listeners.remove(listener)

        def frameGeometry(self):
            return QRect(80, 80, 120, 140)

        def visible_content_rect(self):
            return self.frameGeometry()

    app = QApplication.instance() or QApplication([])
    pet = FakePet()
    config = Config(tmp_path)
    window = ChatWindow(config, "shenshen", pet_window=pet)
    assert window.follow_pet is False
    window.set_follow_pet(True)
    assert window.follow_pet is True
    assert len(pet.listeners) == 1
    assert config.get("chat_follow_pet") is True
    window.set_follow_pet(False)
    assert window.follow_pet is False
    assert pet.listeners == []
    assert config.get("chat_follow_pet") is False
    window.set_follow_pet(True)
    window.show()
    app.processEvents()
    window._on_pet_moved(pet)
    assert window._follow_reposition_timer.isActive()
    window._follow_reposition_timer.stop()
    window.close()
    app.processEvents()


def test_no_chat_packaging_uses_isolated_entrypoint():
    no_chat_entry = Path("packaging/pet_entry_no_chat.py").read_text(encoding="utf-8")
    assert "main(enable_chat=False)" in no_chat_entry
    # spec 是构建产物（*.spec 已 gitignore）；干净检出时不存在则跳过，
    # 存在时（本机构建过）校验无 Chat 变体必须排除 pet.chat。
    for spec_name in (
        "dsh-pet-standalone.spec",
        "dsh-pet-standalone-hd.spec",
        "dsh-pet-standalone-gif.spec",
        "dsh-pet-standalone-webm.spec",
    ):
        spec_path = Path(spec_name)
        if not spec_path.is_file():
            continue
        spec = spec_path.read_text(encoding="utf-8")
        assert "pet_entry_no_chat.py" in spec
        assert "'pet.chat'" in spec
    for spec_name in ("dsh-pet-standalone-gif-chat.spec", "dsh-pet-standalone-webm-chat.spec"):
        spec_path = Path(spec_name)
        if not spec_path.is_file():
            continue
        chat_spec = spec_path.read_text(encoding="utf-8")
        assert "pet_entry.py" in chat_spec
        assert "pet_entry_no_chat.py" not in chat_spec


def test_chat_window_uses_transparent_window_around_opaque_rounded_shell(tmp_path: Path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    # 无边框圆角窗：窗口自身透明，只有圆角的 phone-shell 可见（窗外无方形背景）
    assert window.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
    assert "QDialog#chat-window" in window.styleSheet()
    assert "background: transparent" in window.styleSheet()
    assert window.autoFillBackground() is False
    assert window.phone_shell.autoFillBackground() is True
    window.close()
    app.processEvents()


def test_modern_chat_window_icons_are_dark_on_light_surfaces(tmp_path: Path):
    """深色系统下（palette 前景为白）聊天窗图标仍须在浅色表面上可见。

    回归：关闭/最小化/新建/删除等按钮图标曾取 app palette 前景色（深色系统
    下为白色），白底白图不可见。窗口级 menuStyle=modern 应让图标统一为深灰。
    """
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    # 模拟深色系统：palette 前景为白（回归条件——图标曾取 palette 前景色）
    dark_palette = app.palette()
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        dark_palette.setColor(group, QPalette.ColorRole.WindowText, QColor("#ffffff"))
        dark_palette.setColor(group, QPalette.ColorRole.Text, QColor("#ffffff"))
        dark_palette.setColor(group, QPalette.ColorRole.ButtonText, QColor("#ffffff"))
        dark_palette.setColor(group, QPalette.ColorRole.Window, QColor("#1e1e1e"))
        dark_palette.setColor(group, QPalette.ColorRole.Base, QColor("#1e1e1e"))
    app.setPalette(dark_palette)
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert window.property("menuStyle") == "modern"
    for name, size, probe in (
        ("minimize_button", 16, (8, 11)),    # 最小化横线
        ("close_button", 16, (8, 8)),        # ✕ 交叉点附近
        ("new_session_button", 16, (8, 8)),  # 圆形加号
        ("delete_session_button", 15, (8, 8)),
    ):
        button = getattr(window, name)
        image = button.icon().pixmap(size, size).toImage()
        x, y = probe
        color = image.pixelColor(x, y)
        assert color.lightness() < 150, f"{name} 图标应为深色，实际 {color.name()}"
    # 强调色/深色底上的图标应为浅色
    window.set_follow_pet(True)  # 勾选后按钮底为强调色 → 图标应变浅
    assert window.follow_button.property("modernDark") is True
    for name, size in (("send", 17), ("follow_button", 14)):
        button = getattr(window, name)
        image = button.icon().pixmap(size, size).toImage()
        dark = light = 0
        for y in range(image.height()):
            for x in range(image.width()):
                color = image.pixelColor(x, y)
                if color.alpha() == 0:
                    continue
                if color.lightness() < 100:
                    dark += 1
                elif color.lightness() > 170:
                    light += 1
        assert dark == 0, f"{name} 图标不应有深色像素"
        assert light > 0, f"{name} 图标应含浅色像素"
    window.close()
    app.processEvents()


def test_icon_theme_inherits_from_ancestor_widget():
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication, QWidget
    from pet.context_menus.icons import _icon_theme, vector_widget_icon

    app = QApplication.instance() or QApplication([])
    root = QWidget()
    root.setProperty("menuStyle", "modern")
    child = QWidget(root)
    assert _icon_theme(child) == ("modern", False)
    assert _icon_theme(QWidget()) == ("", False)
    accent = QWidget(child)
    accent.setProperty("modernDark", True)
    assert _icon_theme(accent) == ("modern", True)
    # 渲染出的图标颜色跟随继承的主题，深色 palette 不参与
    palette = root.palette()
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#000000"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#000000"))
    root.setPalette(palette)
    icon = vector_widget_icon(child, "minimize", 16)
    color = icon.pixmap(16, 16).toImage().pixelColor(8, 11)
    assert color.lightness() < 150
    app.processEvents()


def test_chat_window_uses_modern_two_pane_ai_chat_layout(tmp_path: Path):
    from PySide6.QtWidgets import QApplication, QWidget
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert window.minimumWidth() >= 520
    assert window.findChild(QWidget, "deepseek-sidebar") is not None
    assert window.findChild(QWidget, "chat-main") is not None
    assert window.findChild(QWidget, "chat-main-header") is not None
    assert window.findChild(QWidget, "new-conversation-button") is not None
    assert window.findChild(QWidget, "floating-composer") is not None
    assert "QFrame#deepseek-sidebar" in window.styleSheet()
    assert "QFrame#chat-main" in window.styleSheet()
    window.close()
    app.processEvents()


def test_legacy_chat_window_renames_current_session(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QInputDialog

    from pet.chat.legacy_widgets import ChatWindow
    from pet.config import Config

    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *args, **kwargs: ("新名字", True)))
    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert window.rename_session_button is not None
    window.rename_current_session()
    assert window.session.custom_title == "新名字"
    assert window.session_combo.currentText() == "新名字"
    # 取消不修改
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *args, **kwargs: ("不应生效", False)))
    window.rename_current_session()
    assert window.session.custom_title == "新名字"
    window.close()
    app.processEvents()


def test_legacy_and_modern_chat_windows_use_independent_modules_and_styles(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.chat.widgets import ChatWindow as ModernChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    legacy = LegacyChatWindow(Config(tmp_path), "shenshen")
    modern = ModernChatWindow(Config(tmp_path), "shenshen")
    assert legacy.minimumWidth() == 380
    assert legacy.maximumWidth() == 560
    assert modern.minimumWidth() >= 520
    assert "#1d2634" in legacy.styleSheet()
    assert "QFrame#deepseek-sidebar" in modern.styleSheet()
    assert legacy.styleSheet() != modern.styleSheet()
    legacy.close()
    modern.close()
    app.processEvents()


def test_chat_ui_style_defaults_modern_and_dispatches_classic_on_request(tmp_path: Path):
    from pet.app import AppShell
    from pet.config import Config

    config = Config(tmp_path)
    assert config.get("chat_ui_style") == "modern"
    manager = AppShell(object(), config, enable_chat=True).instance
    manager.win = object()
    calls = []
    manager.open_modern_chat = lambda: calls.append("modern")
    manager.open_legacy_chat = lambda: calls.append("classic")
    manager.open_chat()
    config.set("chat_ui_style", "classic")
    manager.open_chat()
    assert calls == ["modern", "classic"]


def test_single_modern_menu_routes_to_selected_chat_dispatcher():
    from PySide6.QtWidgets import QApplication, QMenu
    from pet.context_menu import populate_context_menu

    class Config(dict):
        def get(self, key, default=None):
            return super().get(key, default)

    class Pet:
        cfg = Config(character="shenshen", on_top=False)
        on_open_chat_settings = on_open_modern_settings = None
        idles = turns = moves = clicks = acts = []
        playback_speed = scale = 1.0
        drag_physics = no_move = False

        def __init__(self):
            self.calls = []
            self.on_open_chat = lambda: self.calls.append("selected")

        def __getattr__(self, _name):
            return lambda *_args, **_kwargs: None

    app = QApplication.instance() or QApplication([])
    pet = Pet()
    menu = QMenu()
    populate_context_menu(menu, pet)
    next(action for action in menu.actions() if action.text() == "AI 对话").trigger()
    assert pet.calls == ["selected"]
    app.processEvents()


def test_modern_message_rows_hide_identity_and_offer_inline_tools():
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import MessageBubble

    app = QApplication.instance() or QApplication([])
    user = MessageBubble("user", "hello", "shenshen")
    assistant = MessageBubble("assistant", "hi", "shenshen")
    # 身份行（头像 + 署名）只存在于 classic 气泡；现代气泡不建这些控件。
    for bubble in (user, assistant):
        assert bubble.findChild(object, "bubble-avatar") is None
        assert bubble.findChild(object, "bubble-meta") is None
    assert user.findChild(object, "message-copy-button") is not None
    assert user.findChild(object, "message-edit-button") is None
    assert assistant.findChild(object, "message-retry-button") is None
    assert assistant.findChild(object, "message-like-button") is None
    assert assistant.findChild(object, "message-dislike-button") is None
    app.processEvents()


def test_modern_sidebar_groups_sessions_and_exposes_row_action_menu(tmp_path: Path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    headers = [
        window.session_list.item(index).text()
        for index in range(window.session_list.count())
        if window.session_list.item(index).data(Qt.ItemDataRole.UserRole) is None
    ]
    assert "今天" in headers
    session_items = [
        window.session_list.item(index)
        for index in range(window.session_list.count())
        if window.session_list.item(index).data(Qt.ItemDataRole.UserRole)
    ]
    row = window.session_list.itemWidget(session_items[0])
    assert row is not None
    assert row.findChild(object, "session-more-button") is not None
    window.close()
    app.processEvents()


def test_new_conversation_keeps_empty_canvas_on_the_styled_white_surface(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.new_session()
    app.processEvents()
    assert window.message_stack.currentWidget() is window.empty_page
    assert window.empty_page.autoFillBackground() is False
    assert window.scroll.viewport().autoFillBackground() is False
    window.close()
    app.processEvents()


def test_modern_sidebar_multi_select_can_batch_pin_and_delete_sessions(tmp_path: Path, monkeypatch):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog
    from pet.chat import widgets as chat_widgets
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = chat_widgets.ChatWindow(Config(tmp_path), "shenshen")
    first_id = window.session.session_id
    window.new_session()
    second_id = window.session.session_id

    def selector_for(session_id):
        for index in range(window.session_list.count()):
            item = window.session_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == session_id:
                return window.session_list.itemWidget(item).findChild(
                    object, "session-select-button"
                )
        raise AssertionError(f"missing session row: {session_id}")

    window.multi_select_button.click()
    selector_for(first_id).click()
    selector_for(second_id).click()
    assert window.multi_select_button.objectName() == "session-multi-select-button"
    assert window.batch_action_bar.isHidden() is False
    assert window.session_caption.text() == "已选择 2 个对话"
    session_items = [
        window.session_list.item(index)
        for index in range(window.session_list.count())
        if window.session_list.item(index).data(Qt.ItemDataRole.UserRole)
    ]
    assert all(
        window.session_list.itemWidget(item)
        .findChild(object, "session-select-button")
        .isHidden() is False
        for item in session_items
    )

    window.batch_pin_button.click()
    assert window.store.load(first_id, "shenshen").pinned is True
    assert window.store.load(second_id, "shenshen").pinned is True
    assert window.batch_action_bar.isHidden() is True

    monkeypatch.setattr(
        chat_widgets.DeleteConversationDialog,
        "exec",
        lambda _dialog: QDialog.DialogCode.Accepted,
    )
    window.multi_select_button.click()
    selector_for(first_id).click()
    selector_for(second_id).click()
    window.batch_delete_button.click()
    assert window.store.load(first_id, "shenshen") is None
    assert window.store.load(second_id, "shenshen") is None
    assert len(window.store.list("shenshen")) == 1
    window.close()
    app.processEvents()


def test_modern_delete_uses_custom_confirmation_and_respects_cancel(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QDialog
    from pet.chat import widgets as chat_widgets
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = chat_widgets.ChatWindow(Config(tmp_path), "shenshen")
    doomed_id = window.session.session_id
    window.new_session()

    seen = []

    def cancel(dialog):
        seen.append(dialog)
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(chat_widgets.DeleteConversationDialog, "exec", cancel)
    window._session_action(doomed_id, "delete")
    assert window.store.load(doomed_id, "shenshen") is not None
    assert seen[0].objectName() == "delete-conversation-dialog"
    assert seen[0].findChild(object, "confirm-delete-button") is not None

    monkeypatch.setattr(
        chat_widgets.DeleteConversationDialog,
        "exec",
        lambda _dialog: QDialog.DialogCode.Accepted,
    )
    window._session_action(doomed_id, "delete")
    assert window.store.load(doomed_id, "shenshen") is None
    window.close()
    app.processEvents()


def test_modern_header_avatar_uses_pet_image_without_colored_round_backplate(tmp_path: Path):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    avatar = QPixmap(34, 34)
    avatar.fill(Qt.GlobalColor.red)

    class Pet:
        def icon_pixmap(self, size):
            assert size == 34
            return avatar

    window = ChatWindow(Config(tmp_path), "shenshen", pet_window=Pet())
    assert window.avatar_label.text() == ""
    assert window.avatar_label.pixmap() is not None
    assert window.avatar_label.pixmap().isNull() is False
    avatar_style = window.avatar_label.styleSheet()
    assert "background-color" not in avatar_style
    assert "border-radius" not in avatar_style
    window.close()
    app.processEvents()


def test_batch_delete_style_outranks_generic_batch_button_color(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert (
        "QFrame#session-batch-action-bar QPushButton#batch-delete-button"
        in window.styleSheet()
    )
    window.close()
    app.processEvents()


def test_delete_confirmation_uses_visible_rounded_card_surface():
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import DeleteConversationDialog

    app = QApplication.instance() or QApplication([])
    dialog = DeleteConversationDialog(3)
    card = dialog.findChild(object, "delete-dialog-card")
    assert card is not None
    assert "QFrame#delete-dialog-card" in dialog.styleSheet()
    assert "QDialog#delete-conversation-dialog{background:transparent" in dialog.styleSheet()
    assert card.graphicsEffect() is not None
    dialog.close()
    app.processEvents()


def test_chat_session_custom_title_and_pin_round_trip():
    from pet.chat.models import ChatSession

    session = ChatSession.create("shenshen", "provider", "prompt")
    session.custom_title = "置顶会话"
    session.pinned = True
    restored = ChatSession.from_dict(session.to_dict())
    assert restored.custom_title == "置顶会话"
    assert restored.pinned is True


def test_modern_composer_is_single_rounded_card_with_inline_send(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert window.composer.findChild(object, "composer-toolbar") is not None
    parent = window.send.parentWidget()
    assert parent is not None
    assert window.composer.isAncestorOf(window.send)
    style = window.styleSheet()
    assert "QFrame#chat-composer" in style
    assert "border-radius: 18px" in style
    assert "QToolButton#send-button" in style
    window.close()
    app.processEvents()


def test_modern_sidebar_footer_only_keeps_status_and_follow(tmp_path: Path):
    from PySide6.QtWidgets import QApplication, QToolButton
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    footer = window.findChild(object, "sidebar-footer")
    assert footer is not None
    assert window.provider_label.isVisibleTo(footer) is False
    visible_tools = [
        button for button in footer.findChildren(QToolButton)
        if not button.isHidden()
    ]
    # 跟随桌宠 + 删除当前会话 + 清空当前会话（此前两个按钮是孤儿控件）
    assert visible_tools == [
        window.follow_button, window.delete_session_button, window.clear_button,
    ]
    assert window.follow_button.icon().isNull() is False
    assert window.follow_button.minimumHeight() >= 28
    assert window.delete_session_button.icon().isNull() is False
    assert window.clear_button.icon().isNull() is False
    window.close()
    app.processEvents()


def test_modern_new_conversation_button_is_compact_and_elevated(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    button = window.new_session_button
    assert button.maximumHeight() <= 36
    assert button.graphicsEffect() is not None
    assert button.icon().isNull() is False
    window.close()
    app.processEvents()


def test_modern_message_surface_and_toolbar_are_separate_and_pin_and_copy():
    from PySide6.QtWidgets import QToolButton
    from pet.chat.widgets import MessageBubble

    user = MessageBubble("user", "hello", character_id="shenshen")
    assistant = MessageBubble("assistant", "hi", character_id="shenshen")
    assert user.findChild(object, "message-surface") is not None
    assert assistant.findChild(object, "message-surface") is not None
    # 工具条与正文 surface 分离：钉为记忆（pin）+ 复制（copy）两个动作，顺序即视觉顺序
    assert [button.objectName() for button in user.tools.findChildren(QToolButton)] == [
        "message-pin-button",
        "message-copy-button",
    ]
    assert [button.objectName() for button in assistant.tools.findChildren(QToolButton)] == [
        "message-pin-button",
        "message-copy-button",
    ]


def test_modern_composer_supports_file_picker_state_and_drop_payload(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatComposer

    app = QApplication.instance() or QApplication([])
    document = tmp_path / "notes.txt"
    document.write_text("附件正文", encoding="utf-8")
    image = tmp_path / "preview.png"
    image.write_bytes(b"small-image-payload")
    composer = ChatComposer()
    composer.add_attachments([document, image])
    assert composer.acceptDrops() is True
    assert composer.mode_button is None
    assert composer.input.maximumHeight() <= 72
    assert composer.attachment_paths == [document.resolve(), image.resolve()]
    assert composer.attachment_strip.isHidden() is False
    prompt = composer.attachment_prompt()
    assert "notes.txt" in prompt
    assert "附件正文" in prompt
    image_payloads = composer.image_payloads()
    assert image_payloads[0]["type"] == "image_url"
    assert image_payloads[0]["image_url"]["url"].startswith("data:image/png;base64,")
    composer.clear_attachments()
    assert composer.attachment_paths == []
    app.processEvents()


def test_modern_sidebar_becomes_overlay_drawer_on_compact_width(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(760, 600)
    window.show()
    app.processEvents()
    assert window.property("compactLayout") is True
    assert window.sidebar.isHidden()
    assert window.sidebar_toggle_button.isVisible()
    window.toggle_sidebar()
    app.processEvents()
    assert window.sidebar.isVisible()
    assert window.sidebar.property("overlayDrawer") is True
    assert window.sidebar_scrim.isVisible()
    window.toggle_sidebar()
    assert window.sidebar.isHidden()
    window.close()
    app.processEvents()


def test_compact_sidebar_scrim_starts_at_actual_drawer_edge(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(620, 600)
    window.show()
    app.processEvents()
    window.toggle_sidebar()
    app.processEvents()
    assert window.sidebar_scrim.x() == window.sidebar.geometry().right() + 1
    assert window.sidebar_scrim.width() == window.phone_shell.width() - window.sidebar.width()
    window.close()
    app.processEvents()


def test_error_message_has_rounded_surface_and_single_error_row():
    from PySide6.QtWidgets import QApplication, QHBoxLayout
    from pet.chat.widgets import MessageBubble

    app = QApplication.instance() or QApplication([])
    bubble = MessageBubble("assistant", "请求失败：HTTP 400", "shenshen")
    bubble.set_state("error")
    assert bubble.surface.property("state") == "error"
    assert bubble.error_actions.isVisibleTo(bubble)
    assert isinstance(bubble.error_actions.layout(), QHBoxLayout)
    assert bubble.status_label.parentWidget() is bubble.error_actions
    assert bubble.retry_button.parentWidget() is bubble.error_actions
    assert bubble.tools.isHidden()
    margins = bubble.surface.layout().contentsMargins()
    assert margins.left() >= 10
    assert margins.right() >= 10
    assert margins.top() >= 8
    assert margins.bottom() >= 8
    bubble.deleteLater()
    app.processEvents()


def test_attachment_chip_has_thumbnail_and_an_always_visible_remove(tmp_path: Path):
    """D3.3 + 台账 B5：删除位**常显**（两个入口同一个值），缩略图与点掉后的效果不变。"""
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import AttachmentChip, ChatComposer

    app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "preview.png"
    image = QImage(24, 24, QImage.Format.Format_ARGB32)
    image.fill(0xFF55AAEE)
    assert image.save(str(image_path))
    composer = ChatComposer()
    composer.add_attachments([image_path])
    chip = composer.attachment_strip.findChild(AttachmentChip)
    assert chip is not None
    assert chip.preview.pixmap().isNull() is False
    # 常显：一次 enterEvent 都没有，删除位也在；进出鼠标不改它
    assert chip.remove_button.isHidden() is False
    chip.enterEvent(None)
    assert chip.remove_button.isHidden() is False
    chip.leaveEvent(None)
    assert chip.remove_button.isHidden() is False
    chip.remove_button.click()
    assert composer.attachment_paths == []
    app.processEvents()


def test_file_drop_is_intercepted_by_input_instead_of_inserting_file_url(tmp_path: Path):
    from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
    from PySide6.QtGui import QDropEvent
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatComposer

    app = QApplication.instance() or QApplication([])
    path = tmp_path / "test.log"
    path.write_text("hello", encoding="utf-8")
    composer = ChatComposer()
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(path))])
    event = QDropEvent(
        QPointF(5, 5), Qt.DropAction.CopyAction, mime,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
    )
    composer.input.dropEvent(event)
    assert composer.attachment_paths == [path.resolve()]
    assert "file://" not in composer.input.toPlainText()
    app.processEvents()


def test_assistant_message_expands_to_available_timeline_width(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 700)
    bubble = window._add("assistant", "很长的回复" * 30)
    window.show()
    app.processEvents()
    available = window.scroll.viewport().width() - 2 * window.message_horizontal_margin
    assert bubble.width() >= available - 8
    window.close()
    app.processEvents()


def _trailing_blank_below_last_message(window) -> int:
    """末条消息行底边到时间线内容区底边之间的空白（已扣掉布局下边距）。"""
    layout = window.message_host_layout
    bottom_margin = layout.contentsMargins().bottom()
    last_bottom = None
    for index in range(layout.count()):
        item = layout.itemAt(index)
        if item.layout() is not None:
            last_bottom = item.geometry().bottom()
    if last_bottom is None:
        return window.timeline_host.height()
    return (window.timeline_host.height() - bottom_margin) - last_bottom - 1


def test_modern_chat_trailing_blank_does_not_grow_with_message_count(tmp_path: Path):
    """#191：助手气泡纵向策略 Minimum 把偏大的 sizeHint 当行最小高，累计出的差额
    全部落到时间线末尾唯一的 Expanding 垫上，表现为「末条消息下方空白随轮数单调
    增长」。内容比视口高时空白只应随轮数下降（内容变高），绝不会回升；因此断言
    每次加消息后的空白都不比上一次多出一档布局 spacing（24px）以上。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    samples = [
        "你好呀，今天想聊点什么？",
        "我最近在做一个桌宠项目，用 PySide6 写的，窗口是无边框的，"
        "结果聊天窗口在对话变多之后底部会出现越来越大的空白，不知道是什么原因。",
        "这条是短回复。",
        "从现象看，空白出现在最后一条消息气泡的下方，而且轮数越多空白越大；"
        "如果每个气泡后面都追加了一个多余的空行或 margin，累积起来就会正好是这个效果。",
    ]

    blanks = []
    for count in (5, 10, 20):
        window = ChatWindow(Config(tmp_path / f"n{count}"), "shenshen")
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        window.resize(695, 661)
        window.show()
        for _ in range(40):
            app.processEvents()
        for index in range(count):
            window._add("user" if index % 2 == 0 else "assistant", samples[index % len(samples)])
            for _ in range(25):
                app.processEvents()
        for _ in range(80):
            app.processEvents()
        blanks.append(_trailing_blank_below_last_message(window))
        window.close()
        app.processEvents()

    growth = [after - before for before, after in zip(blanks, blanks[1:])]
    assert max(growth) <= 24, (blanks, growth)


def test_status_and_model_are_in_header_not_sidebar(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    assert window.status.parentWidget().objectName() == "header-status"
    assert window.status_dot.parentWidget().objectName() == "header-status"
    assert window.provider_label.parentWidget().objectName() == "header-status"
    assert window.provider_label.text() == window.settings.active_config.model
    assert window.status.isVisibleTo(window.title_bar)
    window.close()
    app.processEvents()


def test_empty_provider_response_becomes_visible_error(tmp_path: Path):
    import time

    from PySide6.QtWidgets import QApplication
    from pet.chat.models import ProviderConfig
    from pet.chat.service import ChatService

    class EmptyProvider:
        def stream(self, messages, config, cancel):
            if False:
                yield ""

    app = QApplication.instance() or QApplication([])
    service = ChatService(provider=EmptyProvider())
    errors = []
    finished = []
    service.error.connect(lambda _rid, text: errors.append(text))
    service.finished.connect(lambda _rid, text: finished.append(text))
    service.send([], ProviderConfig(
        provider_id="test", name="test", base_url="http://invalid", model="test"
    ))
    deadline = time.time() + 2
    while service.busy and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert finished == []
    assert errors and "未返回" in errors[0]


def test_streaming_reply_uses_typewriter_and_finishes_after_buffer_drains(tmp_path: Path):
    import time
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window._bubble = window._add("assistant", "")
    window._controller.active_request_id = "request"
    text = "这是一段用于确认逐字输出效果的流式回复。"
    window._delta("request", text)
    assert window._bubble.content != text
    window._finished("request", text)
    deadline = time.time() + 5
    while window._bubble.content != text and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert window._bubble.content == text
    assert window.session.messages[-1].content == text
    window.close()
    app.processEvents()


def test_session_switch_during_typewriter_drain_does_not_cross_write(tmp_path: Path):
    """模型已完成、打字机仍在排空时切换会话：不得把上一轮回复写进新会话。

    回归背景：_reset 此前不停止 _typewriter_timer、不清 _pending_output /
    _pending_finish_text，切会话后迟到的 tick 会把旧回复 append+save 到
    新会话（原会话丢回复、新会话多幻影消息）。
    """
    import time
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.chat.models import ChatMessage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    # 模拟：service 已不忙（模型返回完毕），打字机仍在逐字排空
    window._controller.active_request_id = "request"
    window._pending_output = "残留输出"
    window._pending_finish_text = "完整的旧回复"
    window._typewriter_timer.start()
    window.session.messages.append(ChatMessage("user", "旧提问"))
    old_session = window.session

    window.new_session()

    assert not window._typewriter_timer.isActive()
    assert window._pending_output == ""
    assert window._pending_finish_text is None
    assert window.session is not old_session
    assert all(m.role != "assistant" for m in window.session.messages)
    # 事件循环再转一会儿，确认没有迟到的 tick 把旧回复写进新会话
    deadline = time.time() + 0.5
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert all(m.role != "assistant" for m in window.session.messages)
    window.close()
    app.processEvents()


def test_image_payloads_skips_deleted_attachments(tmp_path: Path):
    """附件文件已删除时发送图片不得抛 FileNotFoundError。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatComposer

    app = QApplication.instance() or QApplication([])
    composer = ChatComposer()
    image = tmp_path / "a.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    composer.add_attachments([str(image)])
    assert len(composer.attachment_paths) == 1
    image.unlink()
    assert composer.image_payloads() == []
    composer.deleteLater()
    app.processEvents()


def test_enter_while_ime_composing_does_not_send():
    """输入法组合中回车用于上屏候选，不得触发发送（现代+经典两套）。"""
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QInputMethodEvent, QKeyEvent
    from PySide6.QtWidgets import QApplication

    from pet.chat.legacy_widgets import ChatComposer as LegacyComposer
    from pet.chat.widgets import ChatComposer as ModernComposer

    app = QApplication.instance() or QApplication([])
    for composer_type in (ModernComposer, LegacyComposer):
        composer = composer_type()
        sent = []
        composer.send_requested.connect(lambda: sent.append(1))
        enter = QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier
        )

        # 未组合：回车直接发送
        assert composer.eventFilter(composer.input, enter) is True
        assert sent == [1]

        # 组合中：回车不发送，交给输入法
        im = QInputMethodEvent("拼音候选", [])
        composer.eventFilter(composer.input, im)
        assert composer._ime_composing is True
        assert composer.eventFilter(composer.input, enter) is False
        assert sent == [1]

        # 提交后：恢复发送
        commit = QInputMethodEvent()
        commit.setCommitString("候选")
        composer.eventFilter(composer.input, commit)
        assert composer._ime_composing is False
        assert composer.eventFilter(composer.input, enter) is True
        assert sent == [1, 1]
        composer.deleteLater()
    app.processEvents()


def _settle(app, seconds: float = 0.6) -> None:
    """泵事件到布局落定（贴底欠账靠 rangeChanged 追平，需要真的走几拍）。"""
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)


def _drain_typewriter(win) -> None:
    guard = 0
    while win._pending_output and guard < 20000:
        win._typewriter_tick()
        guard += 1


def test_sent_message_stays_visible_without_manual_scroll(tmp_path: Path):
    """用户自己发的那条消息必须入视——回归：_add 只更新高度、从不贴底。

    实机取证（probe-chat-baseline2.py，1180x720、单条超长用户消息）：
    修复前 value=2433 max=5206 gap=2773 → 整条用户气泡落在视口下方，
    用户必须先手动滚轮才看得见自己发的内容。
    """
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    for index in range(12):
        window._add("assistant", f"历史第 {index} 条。" * 40)
    window.show()
    app.processEvents()
    _settle(app)

    window._add("user", "这是一条非常长的用户输入。" * 120)
    _settle(app)
    bar = window.scroll.verticalScrollBar()
    assert bar.maximum() > 0, "超长用户消息应让内容溢出（否则本用例失去意义）"
    assert bar.value() >= bar.maximum() - 24, (
        f"发出的消息必须可见：value={bar.value()} max={bar.maximum()}"
    )

    # 流式回复过程中持续贴底，回复完成也不需要再手动上滑
    window._controller.active_request_id = "sent-msg-req"
    window._bubble = window._add("assistant", "")
    window._text = ""
    reply = "AI 的长回复内容。" * 120
    for start in range(0, len(reply), 25):
        window._delta("sent-msg-req", reply[start:start + 25])
        _drain_typewriter(window)
        app.processEvents()
    window._finished("sent-msg-req", reply)
    _drain_typewriter(window)
    _settle(app)
    bar = window.scroll.verticalScrollBar()
    assert window._bubble.state == "normal"
    assert bar.value() >= bar.maximum() - 24, (
        f"回复完成后必须停在底部：value={bar.value()} max={bar.maximum()}"
    )
    window.close()
    app.processEvents()


def test_resize_keeps_following_reader_at_bottom(tmp_path: Path):
    """改窗口尺寸导致气泡重新折行时，跟随中的读者仍停在最新消息。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    for index in range(10):
        window._add("assistant", f"第 {index} 段：" + "这是一段足够长的回复。" * 18)
    window.show()
    app.processEvents()
    _settle(app)
    bar = window.scroll.verticalScrollBar()
    assert bar.maximum() > 0

    window.resize(900, 620)
    _settle(app)
    bar = window.scroll.verticalScrollBar()
    assert bar.value() >= bar.maximum() - 24, (
        f"改尺寸后应仍贴底：value={bar.value()} max={bar.maximum()}"
    )
    window.close()
    app.processEvents()


def test_manual_scroll_up_is_not_yanked_back_by_streaming(tmp_path: Path):
    """用户主动上翻读历史期间，流式输出不得把他拽回底部（跟随=用户意图）。

    「用户自己发消息」是另一条口径（那条消息理应入视，_add(role="user") 会显式
    恢复跟随）；这里守的是**被动到达**的内容：正在读旧消息时不许被拽走。
    """
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    for index in range(12):
        window._add("assistant", f"历史第 {index} 条。" * 40)
    window.show()
    app.processEvents()
    _settle(app)

    bar = window.scroll.verticalScrollBar()
    # 前置条件：内容溢出（有得滚），且此刻贴在底部（_add 会贴底）
    assert bar.maximum() > 0
    assert bar.value() >= bar.maximum() - 24
    bar.setValue(0)  # 用户上翻到顶部
    app.processEvents()
    assert window._stream_follow_output is False

    # 被动的流式输出（另一半在生成）到达：读者必须留在原地
    reply = "被动到达的流式内容。" * 200
    for start in range(0, len(reply), 30):
        window._delta("scroll-up-req", reply[start:start + 30])
        _drain_typewriter(window)
        app.processEvents()
    _settle(app)
    assert bar.value() == 0, (
        f"上翻阅读期间不许被拽回底部：value={bar.value()} max={bar.maximum()}"
    )
    window.close()
    app.processEvents()


def test_modern_chat_pauses_follow_when_user_scrolls_up(tmp_path: Path):
    """上翻阅读历史时暂停自动滚底；回到顶部/底部时按位置更新跟随状态。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(700, 500)
    for index in range(40):
        window._add("assistant", f"第 {index} 条消息。" * 40)
    window.show()
    app.processEvents()
    app.processEvents()
    bar = window.scroll.verticalScrollBar()
    if bar.maximum() <= 0:
        window.close()
        app.processEvents()
        pytest.skip("offscreen 下内容高度不足以产生滚动条")
    # 用户滚动到底部 → 跟随
    bar.setValue(bar.maximum())
    app.processEvents()
    assert window._stream_follow_output is True
    # 用户上翻 → 暂停跟随
    bar.setValue(0)
    app.processEvents()
    assert window._stream_follow_output is False
    window.close()
    app.processEvents()


def test_session_switch_lands_at_bottom(tmp_path: Path):
    """切换会话再切回长会话，必须落在最新消息底部。

    回归背景：切会话时 _bottom 的 singleShot(0) 早于布局重算（maximum 仍为
    0），切回长会话后停在顶部；加 80ms 兜底拍修复。
    """
    import time
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.chat.models import ChatMessage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(700, 500)
    long_a = window._new_session()
    for index in range(30):
        long_a.messages.append(ChatMessage("assistant", f"长会话 A 第 {index} 条。" * 20))
    window.store.save(long_a)
    short_b = window._new_session()
    for _ in range(2):
        short_b.messages.append(ChatMessage("assistant", "短会话 B 消息。" * 20))
    window.store.save(short_b)

    window.show()
    app.processEvents()
    window.select_session(long_a.session_id)
    app.processEvents()
    window.select_session(short_b.session_id)
    app.processEvents()
    window.select_session(long_a.session_id)
    deadline = time.time() + 1
    bar = window.scroll.verticalScrollBar()
    while not (bar.value() >= bar.maximum() - 24) and time.time() < deadline:
        app.processEvents()
        time.sleep(0.01)
    assert bar.value() >= bar.maximum() - 24, (
        f"切回长会话应落在底部（max={bar.maximum()} value={bar.value()}）"
    )
    window.close()
    app.processEvents()


def test_append_look_sync_persists_to_session(tmp_path: Path):
    """「看看屏幕」结果必须同步进当前会话并持久化（PR#11 重写后丢失）。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    before = len(window.session.messages)
    window.append_look_sync("[看看屏幕] 前台窗口：测试", "这是屏幕分析结果")
    after = len(window.session.messages)
    assert after == before + 2
    reloaded = window.store.load(window.session.session_id, "shenshen")
    assert reloaded is not None and len(reloaded.messages) == after
    window.close()
    app.processEvents()


def test_quit_closes_active_context_menu_before_leaving_event_loop(monkeypatch):
    import time
    from PySide6.QtWidgets import QApplication
    import pet.window as window_mod
    from pet.window import PetWindow

    events = []

    class FakeMenu:
        def close(self):
            events.append("close")

    class FakeApp:
        def quit(self):
            events.append("quit")

    class FakeQApplication:
        @staticmethod
        def instance():
            return FakeApp()

    class FakePet:
        _active_context_menu = FakeMenu()

        def _save_position(self):
            events.append("save")

    monkeypatch.setattr(window_mod, "QApplication", FakeQApplication)
    PetWindow._request_quit(FakePet())
    # 退出不再保存当前位置（自动移动/抛掷后的位置不覆盖手动放置记忆）
    assert events == ["close"]
    app = QApplication.instance() or QApplication([])
    deadline = time.time() + 0.2
    while events[-1:] != ["quit"] and time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert events == ["close", "quit"]


def test_short_conversation_starts_at_timeline_top_while_composer_stays_bottom(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    bubble = window._add("assistant", "一段高度有限的回复。" * 8)
    window.show()
    app.processEvents()
    app.processEvents()
    bubble_top = bubble.mapTo(window.scroll.viewport(), bubble.rect().topLeft()).y()
    composer_bottom = window.composer_card.mapTo(
        window.chat_main, window.composer_card.rect().bottomLeft()
    ).y()
    assert 0 <= bubble_top <= 60
    assert window.chat_main.height() - composer_bottom <= 32
    window.close()
    app.processEvents()


def test_close_required_menu_callback_runs_only_after_exec_returns(monkeypatch):
    from PySide6.QtCore import QPoint
    import pet.window as window_mod
    from pet.window import PetWindow

    state = {"inside_exec": False}
    calls = []

    class FakeSignal:
        def connect(self, callback):
            self.callback = callback

        def emit(self):
            self.callback()

    class FakeMenu:
        def __init__(self, _parent):
            self.aboutToShow = FakeSignal()
            self.aboutToHide = FakeSignal()
            self.destroyed = FakeSignal()

        def exec(self, _pos):
            state["inside_exec"] = True
            self._deferred_callbacks = [lambda: calls.append(state["inside_exec"])]
            state["inside_exec"] = False

        def findChildren(self, _type):
            return []

        def sizeHint(self):
            from PySide6.QtCore import QSize

            return QSize(120, 180)

        def setLayoutDirection(self, _direction):
            pass

        def deleteLater(self):
            self.destroyed.emit()

    class FakePet:
        def _restore_on_top_after_context_menu(self):
            pass

        def visible_content_rect(self):
            from PySide6.QtCore import QRect

            return QRect(300, 300, 200, 150)

        def _screen_available(self, _screen_name=None):
            from PySide6.QtCore import QRect

            class _Screen:
                @staticmethod
                def availableGeometry():
                    return QRect(0, 0, 1920, 1080)

            return _Screen()

    class _BubbleStub:
        def hide(self):
            pass

    FakePet._speech_bubble = _BubbleStub()

    monkeypatch.setattr(window_mod, "QMenu", FakeMenu)
    monkeypatch.setattr(window_mod, "_populate_context_menu", lambda _menu, _pet: None)
    monkeypatch.setattr(window_mod.QTimer, "singleShot", lambda *args: args[-1]())
    pet = FakePet()
    PetWindow._show_context_menu(pet, QPoint(12, 18))
    assert calls == [False]
    assert pet._active_context_menu is None


def test_context_menu_window_callback_waits_until_old_menu_is_destroyed(monkeypatch):
    from PySide6.QtCore import QPoint

    import pet.window as window_mod
    from pet.window import PetWindow

    calls = []
    timers = []
    created = []

    class FakeSignal:
        def __init__(self):
            self.callbacks = []

        def connect(self, callback):
            self.callbacks.append(callback)

        def emit(self):
            for callback in list(self.callbacks):
                callback()

    class FakeMenu:
        def __init__(self, _parent):
            self.aboutToShow = FakeSignal()
            self.aboutToHide = FakeSignal()
            self.destroyed = FakeSignal()
            self.delete_requested = False
            created.append(self)

        def exec(self, _pos):
            self._deferred_callbacks = [lambda: calls.append("settings")]

        def findChildren(self, _type):
            return []

        def sizeHint(self):
            from PySide6.QtCore import QSize

            return QSize(120, 180)

        def setLayoutDirection(self, _direction):
            pass

        def deleteLater(self):
            self.delete_requested = True

    class FakePet:
        def _restore_on_top_after_context_menu(self):
            pass

        def visible_content_rect(self):
            from PySide6.QtCore import QRect

            return QRect(300, 300, 200, 150)

        def _screen_available(self, _screen_name=None):
            from PySide6.QtCore import QRect

            class _Screen:
                @staticmethod
                def availableGeometry():
                    return QRect(0, 0, 1920, 1080)

            return _Screen()

    class _BubbleStub:
        def hide(self):
            pass

    FakePet._speech_bubble = _BubbleStub()

    monkeypatch.setattr(window_mod, "QMenu", FakeMenu)
    monkeypatch.setattr(window_mod, "_populate_context_menu", lambda _menu, _pet: None)
    monkeypatch.setattr(
        window_mod.QTimer,
        "singleShot",
        lambda *args: timers.append(args[-1]),
    )

    pet = FakePet()
    PetWindow._show_context_menu(pet, QPoint(12, 18))
    menu = created[0]
    assert menu.delete_requested is True
    assert calls == []
    assert timers == []

    menu.destroyed.emit()
    assert calls == []
    assert len(timers) == 1
    timers.pop()()
    assert calls == ["settings"]


def test_context_menu_drops_callbacks_when_owning_pet_is_already_destroyed(monkeypatch):
    from types import SimpleNamespace

    from PySide6.QtCore import QPoint

    import pet.window as window_mod
    from pet.window import PetWindow

    timers = []
    created = []

    class FakeSignal:
        def __init__(self):
            self.callbacks = []

        def connect(self, callback):
            self.callbacks.append(callback)

        def emit(self):
            for callback in list(self.callbacks):
                callback()

    class FakeMenu:
        def __init__(self, _parent):
            self.aboutToShow = FakeSignal()
            self.aboutToHide = FakeSignal()
            self.destroyed = FakeSignal()
            created.append(self)

        def exec(self, _pos):
            self._deferred_callbacks = [lambda: None]

        def findChildren(self, _type):
            return []

        def sizeHint(self):
            from PySide6.QtCore import QSize

            return QSize(120, 180)

        def setLayoutDirection(self, _direction):
            pass

        def deleteLater(self):
            pass

    class FakePet:
        def _restore_on_top_after_context_menu(self):
            pass

        def visible_content_rect(self):
            from PySide6.QtCore import QRect

            return QRect(300, 300, 200, 150)

        def _screen_available(self, _screen_name=None):
            from PySide6.QtCore import QRect

            class _Screen:
                @staticmethod
                def availableGeometry():
                    return QRect(0, 0, 1920, 1080)

            return _Screen()

    class _BubbleStub:
        def hide(self):
            pass

    FakePet._speech_bubble = _BubbleStub()

    monkeypatch.setattr(window_mod, "QMenu", FakeMenu)
    monkeypatch.setattr(window_mod, "_populate_context_menu", lambda _menu, _pet: None)
    monkeypatch.setattr(
        window_mod, "shiboken6", SimpleNamespace(isValid=lambda _obj: False), raising=False
    )
    monkeypatch.setattr(
        window_mod.QTimer, "singleShot", lambda *args: timers.append(args)
    )

    pet = FakePet()
    PetWindow._show_context_menu(pet, QPoint(12, 18))
    created[0].destroyed.emit()
    assert timers == []


def test_close_required_actions_are_queued_while_menu_is_visible():
    from PySide6.QtWidgets import QApplication, QMenu
    from pet.context_menus.shared import add_action, take_deferred_menu_callbacks

    app = QApplication.instance() or QApplication([])
    calls = []
    menu = QMenu()
    action = add_action(menu, "AI 对话", None, lambda: calls.append("open"), close_on_trigger=True)
    menu.show()
    app.processEvents()
    action.trigger()
    assert calls == []
    callbacks = take_deferred_menu_callbacks(menu)
    assert len(callbacks) == 1
    callbacks[0]()
    assert calls == ["open"]
    menu.close()
    app.processEvents()


def test_conversation_mode_pins_composer_to_bottom_and_top_aligns_short_messages(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    window._add("user", "你好")
    window._add("assistant", "一条比较短的回复。")
    window.show()
    app.processEvents()
    app.processEvents()
    composer_bottom = window.composer_card.mapTo(
        window.chat_main, window.composer_card.rect().bottomLeft()
    ).y()
    first_bubble = window._bubbles[0]
    bubble_top = first_bubble.mapTo(window.scroll.viewport(), first_bubble.rect().topLeft()).y()
    assert window.chat_main.height() - composer_bottom <= 32
    assert 0 <= bubble_top <= 60
    assert window.scroll.verticalScrollBar().maximum() == 0
    window.close()
    app.processEvents()


def test_empty_conversation_centers_prompt_and_composer_as_one_group(tmp_path: Path):
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    window.show()
    app.processEvents()
    app.processEvents()
    group_top = window.scroll.mapTo(window.chat_main, window.scroll.rect().topLeft()).y()
    group_bottom = window.composer_card.mapTo(
        window.chat_main, window.composer_card.rect().bottomLeft()
    ).y()
    group_center = (group_top + group_bottom) / 2
    assert abs(group_center - window.chat_main.height() / 2) <= 40
    assert window.scroll.verticalScrollBar().maximum() == 0
    window.close()
    app.processEvents()


def test_long_conversation_scrolls_only_after_timeline_overflows(tmp_path: Path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication
    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.resize(1180, 720)
    for index in range(8):
        window._add("assistant", f"第 {index + 1} 段：" + "这是一段足够长的回复。" * 18)
    window.show()
    app.processEvents()
    app.processEvents()
    assert window.scroll.verticalScrollBar().maximum() > 0
    assert (
        window.scroll.horizontalScrollBarPolicy()
        == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    )
    assert window.scroll.horizontalScrollBar().isVisible() is False
    composer_bottom = window.composer_card.mapTo(
        window.chat_main, window.composer_card.rect().bottomLeft()
    ).y()
    assert window.chat_main.height() - composer_bottom <= 32
    window.close()
    app.processEvents()


def test_present_dialog_restores_a_minimized_chat_window(tmp_path: Path):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog
    from pet.app import AppShell
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    owner = AppShell(app, Config(tmp_path))
    dialog = QDialog()
    dialog.showMinimized()
    app.processEvents()
    assert dialog.windowState() & Qt.WindowState.WindowMinimized
    owner.instance._present_dialog(dialog)
    app.processEvents()
    assert not dialog.windowState() & Qt.WindowState.WindowMinimized
    assert dialog.isVisible()
    dialog.close()
    app.processEvents()


def test_quit_runs_immediately_when_native_menu_has_already_returned(monkeypatch):
    import pet.window as window_mod
    from pet.window import PetWindow

    events = []

    class FakeApp:
        def quit(self):
            events.append("quit")

    class FakeQApplication:
        @staticmethod
        def instance():
            return FakeApp()

    class FakePet:
        _active_context_menu = None

        def _save_position(self):
            events.append("save")

    monkeypatch.setattr(window_mod, "QApplication", FakeQApplication)
    PetWindow._request_quit(FakePet())
    # 退出不再保存当前位置
    assert events == ["quit"]


def test_pet_animation_and_self_talk_defaults_are_persisted(tmp_path: Path):
    from pet.config import (
        DEFAULT_SELF_TALK_TEXTS,
        Config,
    )

    cfg = Config(tmp_path)
    assert cfg.get("animation_gap_seconds") == 0.0
    assert cfg.get("self_talk_enabled") is False
    assert cfg.get("self_talk_texts") == DEFAULT_SELF_TALK_TEXTS
    cfg.set("animation_gap_seconds", 2.5)
    cfg.set("self_talk_enabled", True)
    cfg.set("self_talk_min_interval", 12.0)
    cfg.set("self_talk_max_interval", 30.0)
    cfg.set("self_talk_texts", ["one", "two"])
    cfg.save()
    loaded = Config(tmp_path)
    assert loaded.get("animation_gap_seconds") == 2.5
    from pet.settings_slot_config import route_settings_config

    profile = route_settings_config(Config(tmp_path, instance_id="slot-0"))
    assert profile.get("self_talk_enabled") is True
    assert profile.get("self_talk_texts") == ["one", "two"]


def test_reference_animation_materials_are_folder_classified():
    from pet import catalog

    root = Path("assets/characters/shenshen/videos")
    files = list(root.rglob("*.webm"))
    names = [path.stem for path in files]
    folder_map = {path.stem: path.parent.name for path in files}
    folder_files = {}
    for path in files:
        folder_files.setdefault(path.parent.name, []).append(path.stem)
    categories = catalog.build_categories(
        names,
        folder_map=folder_map,
        folder_files=folder_files,
    )
    assert len(files) >= 90
    assert categories["idle"] == "待机呼吸休闲"
    assert categories["turn"] == "东张西望"
    assert "点击回应-元气挥手" in categories["clicks"]
    assert "小幅度原地360度旋转展示" in categories["acts"]
    # 上游同步：工作状态与碎碎念动画应进入随机动作池。
    for synced_name in (
        "工作状态-原地踱步张望",
        "工作状态-垂头叹气冒汗",
        "工作状态-忙碌点按",
        "工作状态-思考冒泡",
        "工作状态-清点归档",
        "工作状态-雀跃庆祝",
        "碎碎念-发呆碎碎念",
        "碎碎念-对屏碎碎念",
        "碎碎念-擦桌碎碎念",
    ):
        assert synced_name in categories["acts"], synced_name

def test_pet_speech_bubble_prefers_centered_position_above_character():
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication
    from pet.speech_bubble import PetSpeechBubble

    app = QApplication.instance() or QApplication([])
    bubble = PetSpeechBubble()
    anchor = QRect(300, 280, 120, 140)
    bubble.show_text("好模型……", anchor, duration_ms=500)
    app.processEvents()
    assert abs(bubble.geometry().center().x() - anchor.center().x()) <= 2
    assert bubble.geometry().bottom() < anchor.top()
    bubble.close()


def test_webm_playback_speed_updates_timer_before_and_after_start():
    from PySide6.QtWidgets import QApplication
    from pet.webm_clip import WebMClip

    app = QApplication.instance() or QApplication([])
    clip = WebMClip(Path("assets/characters/shenshen/videos/idle/待机呼吸休闲.webm"))
    clip.warm_meta()
    clip.set_playback_speed(2.0)
    assert clip._timer.interval() <= 22
    clip.start()
    app.processEvents()
    assert clip._timer.interval() <= 22
    clip.stop()
    clip.set_playback_speed(0.5)
    assert clip._timer.interval() >= 80

@pytest.mark.skipif(
    not Path("assets/characters_gif").is_dir(),
    reason="GIF 派生素材未生成（本地/CI 可选生成，不作为必需检查）",
)
def test_webm_and_gif_animation_sets_are_in_sync():
    webm_root = Path("assets/characters")
    gif_root = Path("assets/characters_gif")
    webm_rel = {
        path.relative_to(webm_root).with_suffix(".gif")
        for path in webm_root.rglob("*.webm")
    }
    gif_rel = {
        path.relative_to(gif_root)
        for path in gif_root.rglob("*.gif")
    }
    assert webm_rel
    assert webm_rel == gif_rel


def test_config_variant_dir_and_legacy_migration(tmp_path, monkeypatch):
    """变体使用独立配置目录，并从旧共享目录一次性迁移配置与会话。"""
    from pet import config as config_mod

    legacy = tmp_path / "dsh-pet-standalone"
    legacy.mkdir()
    (legacy / "config.json").write_text('{"version": 3, "scale": 0.85}', encoding="utf-8")
    (legacy / "sessions").mkdir()

    monkeypatch.setattr(config_mod, "APP_DIR_NAME", "dsh-pet-standalone-webm-chat")
    cfg = config_mod.Config(tmp_path)
    assert cfg.dir == tmp_path / "dsh-pet-standalone-webm-chat"
    assert cfg.path.is_file()
    assert cfg.get("scale") == 0.85
    assert (cfg.dir / "sessions").is_dir()

    # 新目录已存在时不再重复迁移，且直接读取迁移后的配置
    cfg2 = config_mod.Config(tmp_path)
    assert cfg2.get("scale") == 0.85


def test_config_shared_dir_when_no_variant_marker(tmp_path):
    """源码运行（无 build_variant 标识）时仍使用共享目录。"""
    from pet import config as config_mod

    cfg = config_mod.Config(tmp_path)
    assert cfg.dir == tmp_path / "dsh-pet-standalone"


def test_provider_config_verify_ssl_roundtrip():
    p = ProviderConfig("t", verify_ssl=False)
    assert p.to_dict()["verify_ssl"] is False
    p2 = ProviderConfig.from_dict("t", p.to_dict())
    assert p2.verify_ssl is False
    # 旧配置没有该字段时默认开启校验
    p3 = ProviderConfig.from_dict("t", {"name": "old"})
    assert p3.verify_ssl is True


def test_ssl_context_selection():
    assert _make_ssl_context(False).verify_mode == ssl.CERT_NONE
    assert _make_ssl_context(True).verify_mode == ssl.CERT_REQUIRED


def test_cert_error_detection():
    assert _is_cert_verify_error(
        ssl.SSLError("certificate verify failed: self-signed certificate in certificate chain")
    ) is True
    assert _is_cert_verify_error(TimeoutError("timed out")) is False


def test_connection_test_happy_path(tmp_path):
    import http.server

    from pet.chat.providers import OpenAICompatibleProvider, test_connection

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            if '"stream": true' in body.decode("utf-8", "replace"):
                out = b'data: {"choices":[{"delta":{"content":"pong"}}]}\n\ndata: [DONE]\n\n'
            else:
                out = json.dumps({"choices": [{"message": {"content": "pong"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        cfg = ProviderConfig("t", base_url=f"http://127.0.0.1:{port}", model="x")
        ok, msg = test_connection(cfg)
        assert ok is True
        assert "200" in msg
        # 同一配置走 stream 也应成功
        provider = OpenAICompatibleProvider()
        chunks = list(provider.stream([{"role": "user", "content": "hi"}], cfg, threading.Event()))
        assert "".join(chunks) == "pong"
    finally:
        server.shutdown()
        server.server_close()


def test_stream_surfaces_certificate_hint(monkeypatch):
    from pet.chat.providers import OpenAICompatibleProvider

    def fake_dial(*args, **kwargs):
        raise urllib.error.URLError(
            ssl.SSLError("certificate verify failed: self-signed certificate in certificate chain")
        )

    monkeypatch.setattr(http_util, "dial", fake_dial)
    provider = OpenAICompatibleProvider()
    with pytest.raises(ProviderError) as excinfo:
        list(provider.stream([{"role": "user", "content": "hi"}], ProviderConfig("t"), threading.Event()))
    assert "网络连接失败" in str(excinfo.value)
    assert "跳过 SSL 证书验证" in str(excinfo.value)


def test_connection_test_reports_certificate_hint(monkeypatch):
    from pet.chat.providers import test_connection

    def fake_dial(*args, **kwargs):
        raise urllib.error.URLError(
            ssl.SSLError("certificate verify failed: self-signed certificate in certificate chain")
        )

    monkeypatch.setattr(http_util, "dial", fake_dial)
    ok, msg = test_connection(ProviderConfig("t"))
    assert ok is False
    assert "跳过 SSL 证书验证" in msg


def test_connection_test_reentrant_clicks_do_not_duplicate_requests(tmp_path, monkeypatch):
    """多次点击测试连接：进行中重复调用被忽略，完成后可再次发起；不产生线程崩溃。"""
    import time

    import pet.chat.settings_dialog as sd
    from PySide6.QtWidgets import QApplication
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    dialog = ChatSettingsDialog(Config(tmp_path))
    started = threading.Event()
    release = threading.Event()
    calls = []

    def fake_test(cfg, timeout=10.0):
        calls.append(1)
        started.set()
        release.wait(10)
        return True, "连接成功（HTTP 200）"

    monkeypatch.setattr(sd, "test_connection", fake_test)
    try:
        dialog._run_test()
        assert started.wait(2), "第一次测试未启动"
        dialog._run_test()
        dialog._run_test()
        release.set()
        deadline = time.time() + 5
        while dialog._test_thread is not None and dialog._test_thread.is_alive() and time.time() < deadline:
            time.sleep(0.05)
        assert len(calls) == 1, f"进行中重复点击不应发起新请求，实际 {len(calls)} 次"
        app.processEvents()
        assert dialog.test.isEnabled()
        assert dialog.test.text() == "测试连接"
        # 第二轮：全新阻塞事件，验证"完成后可再次发起 + 进行中重复点击仍被忽略"。
        # 注意必须换新 release：上一轮的 release 已 set，旧事件会让新线程瞬间完成，
        # 使 is_alive() 为 False 而误启动第三个线程（macOS 上时序更快，必然触发）。
        release = threading.Event()
        dialog._run_test()
        assert started.wait(2), "第二轮测试未启动"
        dialog._run_test()
        dialog._run_test()
        release.set()
        deadline = time.time() + 5
        while dialog._test_thread is not None and dialog._test_thread.is_alive() and time.time() < deadline:
            time.sleep(0.05)
        assert len(calls) == 2, f"第二轮进行中重复点击不应发起新请求，实际 {len(calls)} 次"
        app.processEvents()
    finally:
        release.set()
        dialog.close()
        app.processEvents()


def test_chat_settings_dialog_warns_when_keyring_unavailable(tmp_path, monkeypatch):
    """AI 设置对话框在 keyring 不可用时须提示，且 key 仅保留内存（不落盘明文）。"""
    from PySide6.QtWidgets import QApplication

    import pet.chat.settings_dialog as sd
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    warnings = []

    class FakeStore:
        def get(self, _ref):
            return ""

        def set(self, _ref, _value):
            return False

    monkeypatch.setattr(sd, "SecretStore", FakeStore)
    monkeypatch.setattr(sd.QMessageBox, "warning", lambda *a, **k: warnings.append(a))
    dialog = sd.ChatSettingsDialog(Config(tmp_path))
    dialog.key.setText("sk-new")
    dialog.save()
    assert len(warnings) == 1
    assert "系统安全存储" in str(warnings[0][2])
    assert dialog.settings.active_config.api_key == "sk-new"
    app.processEvents()


def test_chat_window_system_notification_when_not_active(tmp_path):
    """聊天窗口非活动时发送系统通知；点击回调可聚焦窗口。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _app = QApplication.instance() or QApplication([])
    calls = []
    win = ChatWindow(
        Config(tmp_path),
        "shenshen",
        notifier=lambda title, message, on_click=None: calls.append((title, message, on_click)),
    )
    try:
        win._show_system_notice("对话完成", "AI 已回复完成，点击查看。")
        assert len(calls) == 1
        assert calls[0][0] == "对话完成"
        assert calls[0][1] == "AI 已回复完成，点击查看。"
        # 点击默认回调应把窗口带回前台（能调用不抛异常即可）
        calls[0][2]()
    finally:
        win.close()
        _app.processEvents()


def test_chat_window_authorization_error_opens_settings(tmp_path):
    """认证失败类系统通知的点击回调应打开 AI 设置。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _app = QApplication.instance() or QApplication([])
    settings_opened = []
    notices = []
    win = ChatWindow(
        Config(tmp_path),
        "shenshen",
        notifier=lambda title, message, on_click=None: notices.append((title, on_click)),
        auth_callback=lambda: settings_opened.append(1),
    )
    try:
        assert win._looks_like_authorization_error("HTTP 401 Unauthorized")
        assert win._looks_like_authorization_error("认证失败：invalid api key")
        assert not win._looks_like_authorization_error("connection reset")
        win._controller.active_request_id = "auth-test"
        win.service.error.emit("auth-test", "HTTP 401 Unauthorized")
        assert len(notices) == 1
        assert notices[0][0] == "需要授权"
        notices[0][1]()
        assert settings_opened == [1]
    finally:
        win.close()
        _app.processEvents()


def test_system_notification_respects_disabled_setting(tmp_path):
    """关闭“系统通知”设置后，即使窗口非活动也不再弹系统通知。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    _app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("system_notifications_enabled", False)
    cfg.save()
    calls = []
    win = ChatWindow(
        cfg,
        "shenshen",
        notifier=lambda title, message, on_click=None: calls.append((title, message)),
    )
    try:
        win._show_system_notice("对话完成", "不应弹出")
        assert calls == []
    finally:
        win.close()
        _app.processEvents()


def _notice_window(tmp_path, *, legacy: bool, calls: list):
    """按目标 UI 建聊天窗（modern / legacy），系统通知收进 ``calls``。"""
    from PySide6.QtWidgets import QApplication

    from pet.config import Config

    if legacy:
        from pet.chat.legacy_widgets import ChatWindow
    else:
        from pet.chat.widgets import ChatWindow
    app = QApplication.instance() or QApplication([])
    win = ChatWindow(
        Config(tmp_path),
        "shenshen",
        notifier=lambda title, message, on_click=None: calls.append((title, message)),
    )
    return app, win


@pytest.mark.parametrize("legacy", [False, True], ids=["modern", "legacy"])
def test_system_notice_skipped_during_quiet_and_not_queued(tmp_path, legacy):
    """免打扰期间两套聊天窗的系统通知都不弹，且不补发（零入队）。"""
    from pet import quiet_mode

    state = quiet_mode.shared_quiet_state()
    state.start(30)
    calls: list = []
    app, win = _notice_window(tmp_path, legacy=legacy, calls=calls)
    try:
        win._show_system_notice("对话完成", "免打扰期间不应弹出")
        assert calls == []
        assert state.pending_count() == 0, "系统通知是即时播报，不进暂存、不延后补发"
        assert state.suppression_active() is True
    finally:
        win.close()
        state.end_now()
        app.processEvents()


@pytest.mark.parametrize("legacy", [False, True], ids=["modern", "legacy"])
def test_system_notice_sent_when_not_quiet(tmp_path, legacy):
    """非免打扰时两套聊天窗照常弹（同一出口不被误压）。"""
    calls: list = []
    app, win = _notice_window(tmp_path, legacy=legacy, calls=calls)
    try:
        win._show_system_notice("对话完成", "AI 已回复完成，点击查看。")
        assert [title for title, _msg in calls] == ["对话完成"]
    finally:
        win.close()
        app.processEvents()


@pytest.mark.parametrize("legacy", [False, True], ids=["modern", "legacy"])
def test_system_notice_follows_fullscreen_equivalent_quiet(tmp_path, legacy):
    """全屏等效免打扰同样压掉系统通知，且判据读配置键而非硬编码。

    ``quiet_also_on_fullscreen`` 默认开 → 全屏期间压；用户关掉它之后同一状态
    不再压——这条双向覆盖证明用的是 ``quiet_mode`` 既有判据（不是另起的状态）。
    """
    from pet import quiet_mode

    quiet_mode.note_fullscreen(True)
    calls: list = []
    app, win = _notice_window(tmp_path, legacy=legacy, calls=calls)
    try:
        win._show_system_notice("对话完成", "全屏等效免打扰期间不应弹出")
        assert calls == []
        win.config.set("quiet_also_on_fullscreen", False)
        win._show_system_notice("对话完成", "关了全屏等效就不再压")
        assert [title for title, _msg in calls] == ["对话完成"]
    finally:
        win.close()
        quiet_mode.note_fullscreen(False)
        app.processEvents()


def test_system_notify_copy_does_not_promise_authorization_notice(tmp_path, monkeypatch):
    """两套设置页的「系统通知」文案不再承诺「需要授权时提醒」。

    那一格承诺对应的是一个整仓零调用的死钩子（两个定义、零调用点），已按裁决删除，
    而不是补一条新的打扰通道。死符号本身由提交前的整仓 grep 零命中守卫（命令见 PR
    报告），故本用例**不写那个标识符**（写进测试就等于让那条 grep 守卫失效），只钉
    用户可见的那一半：两套设置页说明都不再提「授权」，且仍然如实说明它确实会通知的
    两类事件。
    """
    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config
    from pet.settings_widgets import SettingRow

    app, _cfg, page = _make_ai_page(tmp_path, monkeypatch)
    dlg = ChatSettingsDialog(Config(tmp_path))
    try:
        row = next(
            item for item in page.findChildren(SettingRow)
            if item.objectName() == "settingRow_system_notifications_enabled"
        )
        modern_copy = f"{row.label.text()}\n{row.hint_label.text()}"
        assert "授权" not in modern_copy
        assert "对话完成" in modern_copy and "生成失败" in modern_copy
        assert "授权" not in dlg.system_notify_check.text()
        assert "对话完成" in dlg.system_notify_check.text()
    finally:
        dlg.close()
        page.close()
        app.processEvents()


def test_chat_settings_dialog_persists_system_notification_toggle(tmp_path):
    """AI 设置中的“系统通知”开关应能保存并重新读取。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    _app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    dlg = ChatSettingsDialog(cfg)
    try:
        assert dlg.system_notify_check.isChecked() is True
        dlg.system_notify_check.setChecked(False)
        dlg.save()
        assert Config(tmp_path).get("system_notifications_enabled") is False
    finally:
        dlg.close()
        _app.processEvents()


def test_chat_settings_dialog_crop_entry_labels_classic_style(tmp_path):
    """老聊天设置即存对话框只服务经典风格：裁切入口带风格名「肥鱼牌小手机」。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_background", "builtin:whale")
    cfg.save()
    dlg = ChatSettingsDialog(Config(tmp_path))
    try:
        assert "肥鱼牌小手机" in dlg.crop_btn.text()
        assert dlg.crop_btn.isHidden() is False
    finally:
        dlg.close()
        app.processEvents()


def test_chat_settings_dialog_crop_entry_hidden_when_fill_not_cover(tmp_path):
    """经典风格 fill=contain/stretch 时取景框被忽略，裁切入口隐藏；cover 时可见。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    for fill, hidden in (("contain", True), ("stretch", True), ("cover", False)):
        cfg = Config(tmp_path)
        cfg.set("chat_background", "builtin:whale")
        cfg.set("chat_background_fill", fill)
        cfg.save()
        dlg = ChatSettingsDialog(Config(tmp_path))
        try:
            assert dlg.crop_btn.isHidden() is hidden, f"fill={fill}"
        finally:
            dlg.close()
            app.processEvents()


def test_delete_current_session_during_streaming_resets_typewriter(tmp_path: Path, monkeypatch):
    """审查 DS-M6 回归（modern）：删除当前会话时停打字机并丢弃未排空输出，
    防幻影消息写入新加载的会话。"""
    from PySide6.QtWidgets import QApplication, QDialog
    from pet.chat import widgets as chat_widgets
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = chat_widgets.ChatWindow(Config(tmp_path), "shenshen")
    old_id = window.session.session_id
    window._pending_output = "残文"
    window._pending_finish_text = "最终"
    window._controller.active_request_id = "req-1"

    monkeypatch.setattr(
        chat_widgets.DeleteConversationDialog, "exec",
        lambda _d: QDialog.DialogCode.Accepted,
    )
    window._delete_sessions([old_id])

    assert window.session.session_id != old_id
    assert window._pending_output == ""
    assert window._pending_finish_text is None
    assert window._active_request_id is None
    assert window.session.messages == []
    window.close()
    app.processEvents()


def test_legacy_delete_current_session_calls_reset(tmp_path: Path, monkeypatch):
    """审查 DS-M6 回归（legacy）：删除当前会话同样走 _reset 收口。"""
    from PySide6.QtWidgets import QApplication, QDialog
    from pet.chat import widgets as chat_widgets
    from pet.chat.legacy_widgets import ChatWindow as LegacyChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = LegacyChatWindow(Config(tmp_path), "shenshen")
    calls = []
    monkeypatch.setattr(window, "_reset", lambda: calls.append(1))
    # issue #447：legacy 删除现在先过二次确认（与现代窗同一个框），这里替用户点「删除」。
    monkeypatch.setattr(
        chat_widgets.DeleteConversationDialog, "exec",
        lambda _dialog: QDialog.DialogCode.Accepted,
    )
    window.delete_current_session()
    assert calls == [1]
    window.close()
    app.processEvents()


def test_append_message_atomic_across_store_instances(tmp_path: Path):
    """审查 R3 P1 回归：append_message 原子「读-追加-提交」——两个
    SessionStore 实例（模拟 modern/legacy/QuickChat 各持一份）交错发送
    互不覆盖；吸收外部消息时 absorbed=True；会话已删返回 (None, False)。"""
    from pet.chat.models import ChatMessage
    from pet.chat.session_store import SessionStore

    store_a = SessionStore(tmp_path, instance_id="shared")
    store_b = SessionStore(tmp_path, instance_id="shared")  # 同实例目录，另一前端
    s = store_a.create("shenshen", "p", "prompt")
    store_a.save(s)
    store_a.flush()

    # A 先发送（B 的内存快照此后变陈旧）
    out, absorbed = store_a.append_message(s, ChatMessage("user", "A 的消息"))
    assert out is not None and absorbed is False
    store_a.flush()

    # B 用陈旧快照发送：必须吸收 A 的消息而不是覆盖
    out_b, absorbed_b = store_b.append_message(s, ChatMessage("user", "B 的消息"))
    assert out_b is not None and absorbed_b is True
    texts = [m.content for m in out_b.messages]
    assert "A 的消息" in texts and "B 的消息" in texts

    # 会话已删 → (None, False)
    store_a.delete(out_b)
    store_a.flush()
    ghost, absorbed_ghost = store_b.append_message(out_b, ChatMessage("user", "x"))
    assert ghost is None and absorbed_ghost is False


def test_append_message_concurrent_no_lost_messages(tmp_path: Path):
    """并发压力：两个前端各发 20 条，最终 40 条全在。"""
    import threading

    from pet.chat.models import ChatMessage
    from pet.chat.session_store import SessionStore

    store_a = SessionStore(tmp_path, instance_id="shared")
    store_b = SessionStore(tmp_path, instance_id="shared")
    s = store_a.create("shenshen", "p", "prompt")
    store_a.save(s)
    store_a.flush()

    def blast(store, tag):
        for i in range(20):
            store.append_message(s, ChatMessage("user", f"{tag}-{i}"))

    t1 = threading.Thread(target=blast, args=(store_a, "A"))
    t2 = threading.Thread(target=blast, args=(store_b, "B"))
    t1.start(); t2.start(); t1.join(); t2.join()
    store_a.flush()

    final = store_a.load(s.session_id, "shenshen")
    contents = {m.content for m in final.messages}
    assert len(contents) == 40
    assert all(f"A-{i}" in contents for i in range(20))
    assert all(f"B-{i}" in contents for i in range(20))


def test_send_message_resyncs_stale_session_from_disk(tmp_path: Path, monkeypatch):
    """审查 DS-M7 回归：另一前端写过同一会话后，本窗发送先对齐磁盘，
    两条消息都保留（陈旧快照不再整体覆盖）。"""
    from PySide6.QtWidgets import QApplication
    from pet.chat import widgets as chat_widgets
    from pet.chat.models import ChatMessage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = chat_widgets.ChatWindow(Config(tmp_path), "shenshen")
    session_id = window.session.session_id

    disk = window.store.load(session_id, "shenshen")
    disk.messages.append(ChatMessage("user", "来自另一窗口"))
    window.store.save(disk)
    window.store.flush()

    window.input.setPlainText("本窗发送")
    monkeypatch.setattr(window, "_begin_generation", lambda *a, **k: None)
    window.send_message()

    texts = [m.content for m in window.session.messages]
    assert "来自另一窗口" in texts
    assert "本窗发送" in texts
    window.close()
    app.processEvents()


def _make_ai_page(tmp_path, monkeypatch, *, modern_bg="builtin:whale"):
    from PySide6.QtWidgets import QApplication
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    if modern_bg is not None:
        cfg.set("modern_chat_background", modern_bg)
    page = _AiSettingsPage(cfg)
    return app, cfg, page


def test_crop_entry_edits_buffer_and_persists_on_save(tmp_path, monkeypatch):
    """主设置窗的裁切取景：编辑器结果记编辑集，save() 时按背景值合并写 config。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    import pet.chat.crop_dialog as crop_mod

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            assert pix is not None
            self.initial = initial

        def exec(self):
            return True

        def result_box(self):
            return False, (0.1, 0.2, 0.5, 0.6)

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    assert page._bg_crop_edits["builtin:whale"] == [0.1, 0.2, 0.5, 0.6]
    # 未保存前不落盘
    from pet.config import Config
    assert Config(tmp_path).get("chat_bg_crops", {}) == {}
    page.save()
    assert cfg.get("chat_bg_crops", {})["builtin:whale"] == [0.1, 0.2, 0.5, 0.6]
    page.close()
    app.processEvents()


def test_crop_entry_reset_removes_custom_crop(tmp_path, monkeypatch):
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    from pet.config import Config
    other = Config(tmp_path)
    other.set("chat_bg_crops", {"builtin:whale": [0.1, 0.2, 0.5, 0.6], "builtin:furina": [0.9, 0.0, 0.1, 1.0]})
    other.save()  # 磁盘上的已有自定义裁切（编辑器打开时 reload 读磁盘最新）
    import pet.chat.crop_dialog as crop_mod

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            # 已有自定义裁切时编辑器初始框应带上它
            assert list(initial) == [0.1, 0.2, 0.5, 0.6]

        def exec(self):
            return True

        def result_box(self):
            return True, None

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    assert page._bg_crop_edits["builtin:whale"] is None  # None = 重置删除标记
    page.save()
    cfg.save()
    crops = Config(tmp_path).get("chat_bg_crops", {})
    assert "builtin:whale" not in crops, "重置必须从落盘结果里删除该键"
    assert crops["builtin:furina"] == [0.9, 0.0, 0.1, 1.0], "外部其他键必须保留"
    page.close()
    app.processEvents()


def test_crop_entry_initial_box_falls_back_to_theme_focus(tmp_path, monkeypatch):
    """无自定义裁切时，编辑器初始框 = 主题默认 focus。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    import pet.chat.crop_dialog as crop_mod
    from pet.chat.themes import get_theme

    seen = {}

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            seen["initial"] = initial

        def exec(self):
            return False

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    assert tuple(seen["initial"]) == tuple(get_theme("whale")["focus"])
    page.close()
    app.processEvents()


def test_crop_entry_needs_a_background(tmp_path, monkeypatch):
    """纯色（无背景）时不得打开编辑器。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch, modern_bg="")
    import pet.chat.crop_dialog as crop_mod
    opened = []
    monkeypatch.setattr(crop_mod, "CropDialog", lambda *a: opened.append(1))
    page._crop_background()
    assert opened == []
    page.close()
    app.processEvents()


def test_crop_row_visibility_follows_background(tmp_path, monkeypatch):
    """裁切取景行：选了背景才可见，纯色隐藏。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    rows = page.appearance_rows()  # 宿主（外观页）挂行时才构建行引用；持有防 GC 带走控件
    row = page._background_detail_rows[-1]  # 裁切取景是细节行组最后一行
    page.background_select.setCurrentData("builtin:whale")
    assert row.isVisibleTo(page) or not row.isHidden()
    page.background_select.setCurrentData("")
    assert row.isHidden()
    page.close()
    app.processEvents()


def test_crop_row_label_refreshes_with_style(tmp_path, monkeypatch):
    """裁切行标签随对话窗口风格刷新，accessibleName 同步；填充方式提示说明只有填充裁剪支持取景。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    rows = page.appearance_rows()  # 宿主（外观页）挂行时才构建行引用；持有防 GC 带走控件
    row = page._background_crop_row
    assert row.label.text() == "裁切取景（肥鱼版 DeepSeek）"
    assert "肥鱼版 DeepSeek" in row.control.accessibleName()
    assert row.control.accessibleName() == row.label.text(), "屏幕阅读器读到的风格必须与标签一致"
    assert "仅「填充裁剪」支持自定义取景" in page._background_detail_rows[1].hint_label.text()
    page.chat_ui_style.setCurrentData("classic")  # 风格切换即刷新，不用重开窗口
    assert row.label.text() == "裁切取景（肥鱼牌小手机）"
    assert "肥鱼牌小手机" in row.control.accessibleName()
    assert row.control.accessibleName() == row.label.text()
    page.chat_ui_style.setCurrentData("modern")
    assert row.label.text() == "裁切取景（肥鱼版 DeepSeek）"
    assert "肥鱼版 DeepSeek" in row.control.accessibleName()
    assert row.control.accessibleName() == row.label.text()
    assert row is rows[-2]  # 裁切取景是细节行组最后一行
    page.close()
    app.processEvents()


def test_crop_row_hidden_when_fill_not_cover(tmp_path, monkeypatch):
    """fill=contain/stretch 时取景框被渲染路径忽略，裁切行隐藏；切回 cover 重现。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    rows = page.appearance_rows()  # 宿主（外观页）挂行时才构建行引用；持有防 GC 带走控件
    row = page._background_crop_row
    assert not row.isHidden()
    page.background_fill.setCurrentData("contain")  # 走真实信号链路评估可见性
    assert row.isHidden()
    page.background_fill.setCurrentData("stretch")
    assert row.isHidden()
    assert not page._background_detail_rows[0].isHidden(), "只隐藏裁切行，其余细节行仍在"
    page.background_fill.setCurrentData("cover")
    assert not row.isHidden()
    assert row is rows[-2]
    page.close()
    app.processEvents()


def test_crop_row_visibility_reevaluated_on_style_switch(tmp_path):
    """切换对话窗口风格后按新风格的 fill 重估裁切行：另一风格 contain 时隐藏，切回 cover 复现。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("modern_chat_background", "builtin:whale")
    cfg.set("modern_chat_background_fill", "cover")
    cfg.set("chat_background", "builtin:whale")
    cfg.set("chat_background_fill", "contain")
    cfg.save()
    page = _AiSettingsPage(cfg)
    rows = page.appearance_rows()  # 宿主（外观页）挂行时才构建行引用；持有防 GC 带走控件
    row = page._background_crop_row
    try:
        assert not row.isHidden(), "现代风格 fill=cover：裁切行可见"
        page.chat_ui_style.setCurrentData("classic")  # 走到经典风格，其 fill=contain
        assert page._background_style == "classic"
        assert page.background_fill.currentData() == "contain"
        assert row.isHidden(), "切风格后必须按新风格的 fill 重估（contain 隐藏）"
        page.chat_ui_style.setCurrentData("modern")
        assert page.background_fill.currentData() == "cover"
        assert not row.isHidden(), "切回 cover 风格必须复现裁切行"
        assert row is rows[-2]
    finally:
        page.close()
        app.processEvents()


def test_crop_editor_receives_current_style_name(tmp_path, monkeypatch):
    """打开编辑器时把当前风格名传给 CropDialog（窗口标题据此区分风格）。"""
    from PySide6.QtWidgets import QApplication
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_background", "builtin:whale")
    cfg.set("modern_chat_background", "builtin:whale")
    cfg.save()
    page = _AiSettingsPage(cfg)
    import pet.chat.crop_dialog as crop_mod

    seen = {}

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            seen["style"] = style_name

        def exec(self):
            return False

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    assert seen["style"] == "肥鱼版 DeepSeek"
    page.chat_ui_style.setCurrentData("classic")
    page._crop_background()
    assert seen["style"] == "肥鱼牌小手机"
    page.close()
    app.processEvents()


def test_crop_dialog_title_carries_style_name():
    """编辑器窗口标题带调用方传入的风格名。"""
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication
    from pet.chat.crop_dialog import CropDialog

    app = QApplication.instance() or QApplication([])
    dlg = CropDialog(QPixmap(40, 60), None, None, "肥鱼牌小手机")
    try:
        assert "肥鱼牌小手机" in dlg.windowTitle()
    finally:
        dlg.deleteLater()
        app.processEvents()


def test_chat_ui_view_aspect_table_matches_window_defaults():
    """比例表锚点：数值必须等于各风格窗口默认尺寸比，表值被改必红。"""
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT

    assert CHAT_UI_VIEW_ASPECT["modern"] == 960.0 / 700.0
    assert CHAT_UI_VIEW_ASPECT["classic"] == 430.0 / 780.0


def test_clamp_box_uses_passed_aspect():
    """clamp_box 的保比由传入 aspect 决定；缺省退回经典窗比例（430/780）。"""
    from pet.chat.crop_dialog import clamp_box
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT

    # 1:1 底图：选区像素 w/h 直接等于传入的 aspect
    _x, _y, w, h = clamp_box(0.0, 0.0, 0.5, 1.0, CHAT_UI_VIEW_ASPECT["modern"])
    assert w / h == pytest.approx(CHAT_UI_VIEW_ASPECT["modern"])
    # 竖版比例在 1:1 底图上先顶满高，宽度由 clamp 反向收紧
    _x, _y, w, h = clamp_box(0.0, 0.0, 1.0, 1.0, CHAT_UI_VIEW_ASPECT["classic"])
    assert h == pytest.approx(1.0)
    assert w / h == pytest.approx(CHAT_UI_VIEW_ASPECT["classic"])
    # 不传 aspect 时行为与显式传经典比例一致（兼容旧调用）
    assert clamp_box(0.35, 0.2, 0.4, 1.0) == clamp_box(
        0.35, 0.2, 0.4, 1.0, CHAT_UI_VIEW_ASPECT["classic"]
    )


def test_clamp_box_falls_back_to_view_aspect_when_aspect_not_positive():
    """aspect 非正数（0/负）时回退缺省比例，不得除零或产出负尺寸。"""
    from pet.chat.crop_dialog import VIEW_ASPECT, clamp_box

    expected = clamp_box(0.1, 0.2, 0.5, 1.0, VIEW_ASPECT)
    assert clamp_box(0.1, 0.2, 0.5, 1.0, 0.0) == expected
    assert clamp_box(0.1, 0.2, 0.5, 1.0, -VIEW_ASPECT) == expected


def test_crop_dialog_normalizes_existing_box_to_view_aspect():
    """既有框（另一风格存下的横版框）在当前风格打开时被归一到当前比例。"""
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication

    from pet.chat.crop_dialog import CropDialog
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT

    app = QApplication.instance() or QApplication([])
    pix = QPixmap(400, 400)
    stale = (0.05, 0.3, 0.9, 0.6562)  # modern 横版默认框，像素比例 ≈ 1.371
    dlg = CropDialog(pix, stale, None, "肥鱼牌小手机", CHAT_UI_VIEW_ASPECT["classic"])
    try:
        x, y, w, h = dlg.canvas.box()
        assert (w * pix.width()) / (h * pix.height()) == pytest.approx(
            CHAT_UI_VIEW_ASPECT["classic"], rel=1e-9
        )
        assert (x, y, w, h) != stale
        assert x >= 0.0 and y >= 0.0 and x + w <= 1.0 and y + h <= 1.0
    finally:
        dlg.deleteLater()
        app.processEvents()
    # 已是当前比例的框再开一次保持不变（归一幂等）
    same = (0.2244, 0.0, CHAT_UI_VIEW_ASPECT["classic"], 1.0)
    again = CropDialog(pix, same, None, "", CHAT_UI_VIEW_ASPECT["classic"])
    try:
        assert again.canvas.box() == pytest.approx(same)
    finally:
        again.deleteLater()
        app.processEvents()


def test_crop_dialog_default_box_is_vertically_centered():
    """默认框竖向居中（clamp 之后按最终 h 取 (1-h)/2），水平居中保持。"""
    from PySide6.QtGui import QPixmap
    from PySide6.QtWidgets import QApplication

    from pet.chat.crop_dialog import CropDialog
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT

    app = QApplication.instance() or QApplication([])
    pix = QPixmap(400, 400)  # 1:1 底图 + modern：默认框不满高，居中可观测
    dlg = CropDialog(pix, None, None, "肥鱼版 DeepSeek", CHAT_UI_VIEW_ASPECT["modern"])
    try:
        x, y, w, h = dlg.canvas.box()
        assert h < 1.0
        assert y == pytest.approx((1 - h) / 2)
        assert y > 0.0
        assert x == pytest.approx((1 - w) / 2)
    finally:
        dlg.deleteLater()
        app.processEvents()


@pytest.mark.parametrize(
    ("style_id", "style_name", "landscape"),
    [("modern", "肥鱼版 DeepSeek", True), ("classic", "肥鱼牌小手机", False)],
)
def test_crop_dialog_box_keeps_style_view_aspect(style_id, style_name, landscape):
    """编辑器默认选区与滚轮缩放后的像素纵横比 = 当前风格窗口比例，方向也正确。"""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QPixmap, QWheelEvent
    from PySide6.QtWidgets import QApplication

    from pet.chat.crop_dialog import CropDialog
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT

    app = QApplication.instance() or QApplication([])
    pix = QPixmap(400, 400)  # 1:1 底图：选区像素比例由 view_aspect 唯一决定
    expected = CHAT_UI_VIEW_ASPECT[style_id]
    assert (expected > 1.0) is landscape
    dlg = CropDialog(pix, None, None, style_name, expected)
    try:
        dlg.canvas.resize(360, 480)
        _x, _y, w, h = dlg.canvas.box()
        assert (w * pix.width()) / (h * pix.height()) == pytest.approx(expected, rel=1e-9)
        wheel = QWheelEvent(
            QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, -120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        dlg.canvas.wheelEvent(wheel)
        _x, _y, w, h = dlg.canvas.box()
        assert (w * pix.width()) / (h * pix.height()) == pytest.approx(expected, rel=1e-9)
    finally:
        dlg.deleteLater()
        app.processEvents()


def test_crop_editor_receives_style_view_aspect(tmp_path, monkeypatch):
    """两个调用方之一：主设置窗按当前编辑风格把窗口纵横比传给编辑器。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_background", "builtin:whale")
    cfg.set("modern_chat_background", "builtin:whale")
    cfg.save()
    page = _AiSettingsPage(cfg)
    import pet.chat.crop_dialog as crop_mod

    seen = []

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            seen.append(view_aspect)

        def exec(self):
            return False

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    page.chat_ui_style.setCurrentData("classic")
    page._crop_background()
    assert seen == pytest.approx([CHAT_UI_VIEW_ASPECT["modern"], CHAT_UI_VIEW_ASPECT["classic"]])
    page.close()
    app.processEvents()


def test_chat_settings_dialog_crop_uses_classic_aspect(tmp_path, monkeypatch):
    """两个调用方之二：老聊天设置对话框固定服务经典窗，传经典纵横比。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.settings_dialog import ChatSettingsDialog
    from pet.chat.themes import CHAT_UI_VIEW_ASPECT
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_background", "builtin:whale")
    cfg.save()
    import pet.chat.crop_dialog as crop_mod

    seen = []

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            seen.append((style_name, view_aspect))

        def exec(self):
            return False

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    dlg = ChatSettingsDialog(Config(tmp_path))
    try:
        dlg._crop_bg()
    finally:
        dlg.close()
        app.processEvents()
    assert len(seen) == 1
    assert seen[0][0] == "肥鱼牌小手机"
    assert seen[0][1] == pytest.approx(CHAT_UI_VIEW_ASPECT["classic"])


def test_crop_entry_preserves_external_edits_when_untouched(tmp_path, monkeypatch):
    """用户没动裁切编辑器时，save() 不得把构造期快照写回覆盖外部改动。

    老聊天设置对话框是即存语义：主设置窗打开期间它改了 chat_bg_crops，
    主设置窗保存时若无条件回写构造期快照，外部改动被静默回滚。
    """
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    from pet.config import Config
    other = Config(tmp_path)
    other.set("chat_bg_crops", {"builtin:whale": [0.9, 0.0, 0.1, 1.0]})
    other.save()  # 外部即存改动（磁盘；对本窗口内存不可见）
    cfg.reload()  # 镜像宿主契约：_write_config 先 reload 再 save（Config.save 整体写内存视图）
    page.save()
    cfg.save()
    assert Config(tmp_path).get("chat_bg_crops") == {"builtin:whale": [0.9, 0.0, 0.1, 1.0]}
    page.close()
    app.processEvents()


def test_crop_dialog_released_after_use(tmp_path, monkeypatch):
    """裁切编辑器用完必须释放（deleteLater），不随使用次数累积泄漏。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    import pet.chat.crop_dialog as crop_mod

    released = []

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            pass

        def exec(self):
            return False

        def deleteLater(self):
            released.append(1)

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    assert released == [1], "CropDialog 使用后必须 deleteLater"
    page.close()
    app.processEvents()


def test_crop_persists_through_disk_roundtrip(tmp_path, monkeypatch):
    """保存链路落到磁盘：page.save() → config.save() → 新 Config 可读回。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    import pet.chat.crop_dialog as crop_mod

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            pass

        def exec(self):
            return True

        def result_box(self):
            return False, (0.3, 0.3, 0.4, 0.4)

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    page.save()
    cfg.save()
    from pet.config import Config
    assert Config(tmp_path).get("chat_bg_crops", {})["builtin:whale"] == [0.3, 0.3, 0.4, 0.4]
    page.close()
    app.processEvents()


def test_crop_button_disabled_state_for_no_background(tmp_path, monkeypatch):
    """纯色无可裁背景：按钮进入禁用态（不是仍可点的文案提示）。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch, modern_bg="")
    page._crop_background()
    assert page.background_crop_btn.isEnabled() is False
    page.close()
    app.processEvents()


def test_crop_save_merges_only_edited_keys(tmp_path, monkeypatch):
    """动过编辑器后，save() 只覆盖编辑/重置过的键，不得整字典回写快照。

    主设置窗保存前先 config.reload()（磁盘最新），若整字典回写构造期
    快照，打开期间外部对**其他背景**的即存裁切改动会被静默回滚。
    """
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    import pet.chat.crop_dialog as crop_mod

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            pass

        def exec(self):
            return True

        def result_box(self):
            return False, (0.1, 0.1, 0.5, 0.5)

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()  # 编辑了 builtin:whale
    # 外部（老聊天设置，即存）在主设置窗打开期间改了另一个背景的裁切
    from pet.config import Config
    other = Config(tmp_path)
    other.set("chat_bg_crops", {"builtin:furina": [0.9, 0.0, 0.1, 1.0]})
    other.save()
    cfg.reload()  # 镜像宿主契约：_write_config 先 reload 再 ai_page.save()
    page.save()
    crops = cfg.get("chat_bg_crops", {})
    assert crops["builtin:furina"] == [0.9, 0.0, 0.1, 1.0], "外部对其他背景的改动必须保留"
    assert crops["builtin:whale"] == [0.1, 0.1, 0.5, 0.5], "本窗口编辑的键必须生效"
    page.close()
    app.processEvents()


def test_crop_editor_reads_fresh_crops_at_open(tmp_path, monkeypatch):
    """编辑器初始框读打开时的磁盘最新配置，不是构造期/内存快照。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    import pet.chat.crop_dialog as crop_mod
    from pet.config import Config
    other = Config(tmp_path)
    other.set("chat_bg_crops", {"builtin:whale": [0.7, 0.0, 0.3, 1.0]})
    other.save()  # 构造后外部写入磁盘——只有 reload 才看得见

    seen = {}

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            seen["initial"] = initial

        def exec(self):
            return False

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()
    assert list(seen["initial"]) == [0.7, 0.0, 0.3, 1.0]
    page.close()
    app.processEvents()


def test_crop_merge_uses_disk_latest_via_host_reload(tmp_path, monkeypatch):
    """走宿主 _write_config 的真实时序（reload → 各页写键 → ai_page.save()）：
    对话框打开期间外部即存的其他背景裁切必须保留。宿主若丢掉 reload 时序，
    合并读不到磁盘最新，本用例即红。"""
    from PySide6.QtWidgets import QApplication
    import pet.modern_settings_dialog as settings_mod
    import pet.chat.crop_dialog as crop_mod
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("modern_chat_background", "builtin:whale")
    # #271：空身份会话按 slot0 分流，全局键的读源是路由视图另建的主配置（初值只取盘）
    # ——"当前背景是 whale"必须落盘，否则设置页看到的是盘上的空背景、裁切无处可落。
    assert cfg.save() is True
    dialog = settings_mod.ModernSettingsDialog(cfg, include_ai=True)
    page = dialog.ai_page

    class FakeDlg:
        def __init__(self, pix, initial, parent, style_name='', view_aspect=None):
            pass

        def exec(self):
            return True

        def result_box(self):
            return False, (0.1, 0.1, 0.5, 0.5)

        def deleteLater(self):
            pass

    monkeypatch.setattr(crop_mod, "CropDialog", FakeDlg)
    page._crop_background()  # 本窗口编辑 whale 的裁切
    # 外部（老聊天设置，即存）在对话框打开期间改了另一个背景的裁切
    other = Config(tmp_path)
    other.set("chat_bg_crops", {"builtin:furina": [0.9, 0.0, 0.1, 1.0]})
    other.save()
    assert dialog._write_config() is True
    crops = Config(tmp_path).get("chat_bg_crops", {})
    assert crops["builtin:furina"] == [0.9, 0.0, 0.1, 1.0], "外部对其他背景的改动必须保留"
    assert crops["builtin:whale"] == [0.1, 0.1, 0.5, 0.5], "本窗口编辑的键必须生效"
    dialog.close()
    dialog.deleteLater()
    app.processEvents()


def test_background_keys_merge_by_edited_style(tmp_path, monkeypatch):
    """两种对话风格的背景键按脏标记落盘：没编辑过的风格不得回写构造期快照。

    老聊天设置对话框即存：主设置窗打开期间它改了另一风格的背景，
    主设置窗保存时若整体回写快照，外部改动被静默回滚。
    """
    from PySide6.QtWidgets import QApplication
    from pet.chat.ai_settings_page import _AiSettingsPage
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    cfg = Config(tmp_path)
    cfg.set("chat_background", "builtin:whale")
    cfg.set("modern_chat_background", "builtin:furina")
    cfg.save()
    page = _AiSettingsPage(cfg)
    # 外部（老聊天设置，即存）在主设置窗打开期间改了 classic 风格背景
    other = Config(tmp_path)
    other.set("chat_background", "builtin:external")
    other.save()
    # 本窗口只编辑 modern 风格的不透明度
    page.background_opacity.setValue(42)
    cfg.reload()  # 镜像宿主契约：_write_config 先 reload 再 save（Config.save 整体写内存视图）
    page.save()
    cfg.save()
    disk = Config(tmp_path)
    assert disk.get("chat_background") == "builtin:external", "未编辑的风格不得回写构造期快照"
    assert disk.get("modern_chat_background_opacity") == 42, "编辑过的风格键必须生效"
    page.close()
    app.processEvents()


def test_crop_button_reenabled_after_background_fixed(tmp_path, monkeypatch):
    """禁用态的裁切按钮：用户修好背景选择/路径后必须恢复可点（不用切走再切回）。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch, modern_bg="")
    page._crop_background()  # 纯色 → 禁用
    assert page.background_crop_btn.isEnabled() is False
    rows = page.appearance_rows()  # 宿主（外观页）挂行时才构建行引用；持有防 GC 带走控件
    page.background_select.setCurrentData("builtin:whale")
    assert page.background_crop_btn.isEnabled() is True
    # 自定义图片：路径为空禁用，用户手填路径后恢复可点
    page.background_select.setCurrentData("custom")
    page.background_picker.setText("")
    page._crop_background()
    assert page.background_crop_btn.isEnabled() is False
    page.background_picker.edit.setText("C:/some/image.png")
    assert page.background_crop_btn.isEnabled() is True
    page.close()
    app.processEvents()


def test_system_notify_keeps_external_edit_when_untouched(tmp_path, monkeypatch):
    """未拨动系统通知开关时，save() 不得回写构造期快照覆盖外部即存改动。

    老聊天设置对话框即存（pet/chat/settings_dialog.py:437）会写同一键：
    主设置窗打开期间外部把它改成 False，主设置窗保存时若无条件回写
    构造期快照（True），外部改动被静默回滚。
    """
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    from pet.config import Config
    assert page.system_notify_check.isChecked() is True  # 构造期快照值
    other = Config(tmp_path)
    other.set("system_notifications_enabled", False)
    other.save()  # 外部即存改动（磁盘；对本窗口内存不可见）
    cfg.reload()  # 镜像宿主契约：_write_config 先 reload 再 save（Config.save 整体写内存视图）
    page.save()
    cfg.save()
    assert Config(tmp_path).get("system_notifications_enabled") is False, "未触开关时外部值必须保留"
    page.close()
    app.processEvents()


def test_system_notify_toggle_persists_on_save(tmp_path, monkeypatch):
    """用户拨动系统通知开关（toggled 置脏）后，save() 新值必须落盘。"""
    app, cfg, page = _make_ai_page(tmp_path, monkeypatch)
    from pet.config import Config
    page.system_notify_check.setChecked(False)  # 用户拨动 → toggled → 置脏
    cfg.reload()  # 宿主 reload 发生在拨动之后：磁盘旧值不得压过用户新值
    page.save()
    cfg.save()
    assert Config(tmp_path).get("system_notifications_enabled") is False, "拨动后的新值必须生效"
    page.close()
    app.processEvents()


# ---------------------------------------------- 在途请求状态机回归（F6 / X3）


class _GatedChatProvider:
    """可控假 provider：进入 stream 后阻塞，直到测试放行或收到取消。

    取代「固定 sleep 猜时序」：请求真的进到 provider 里（entered 置位）才断言，
    收尾也由 cancel / 放行事件驱动，不赌时间。
    """

    def __init__(self, reply: str = "回复正文") -> None:
        self.reply = reply
        self.entered = threading.Event()
        self.release = threading.Event()

    def stream(self, messages, config, cancel):
        self.entered.set()
        while not self.release.is_set() and not cancel.is_set():
            self.release.wait(0.01)
        if cancel.is_set():
            return
        yield self.reply


class _RecordingPetWindow:
    """只记录桌宠侧的聊天状态（PetChatLink → set_chat_status）。"""

    def __init__(self) -> None:
        self.states: list[str] = []

    def set_chat_status(self, state, text="") -> None:
        self.states.append(state)


def _gated_chat_window(module, tmp_path, monkeypatch):
    """构建 ChatWindow，并把其内部 `ChatService(parent=...)` 换成持有可控
    provider 的真实 service——信号连接仍由窗口自己完成（走真实链路）。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.service import ChatService
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    provider = _GatedChatProvider()
    service = ChatService(provider=provider)

    def _factory(parent=None):
        if parent is not None:
            service.setParent(parent)
        return service

    monkeypatch.setattr(module, "ChatService", _factory)
    pet = _RecordingPetWindow()
    window = module.ChatWindow(Config(tmp_path), "shenshen", pet_window=pet)
    return app, window, provider, pet


def _abort_request(app, window, provider, timeout: float = 10.0) -> None:
    """取消在途请求并等 worker 收尾，避免 QThread 运行中被销毁。"""
    window.service.stop()
    provider.release.set()
    deadline = time.monotonic() + timeout
    while window.service.busy and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert not window.service.busy, "worker 未在宽限期内退出"
    app.processEvents()


def _close_if_alive(window) -> None:
    """收尾用：聊天窗「关闭即销毁」，已经销毁的对象不能再 close()。"""
    import shiboken6

    if window is not None and shiboken6.isValid(window):
        window.close()


def _is_valid(window) -> bool:
    import shiboken6

    return window is not None and shiboken6.isValid(window)


def _pump_until(app, predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


def test_modern_send_switches_composer_to_busy_stop_state(tmp_path, monkeypatch):
    """F6 回归（modern）：`started` 在 `send()` 内同步发出，窗口必须先把本轮
    request id 落到 `_active_request_id`——否则 `_started` 的首行 id 过滤恒命中，
    发送后既不进忙态、按钮不变停止，桌宠也不切思考态。"""
    from pet.chat import widgets as chat_widgets

    app, window, provider, pet = _gated_chat_window(chat_widgets, tmp_path, monkeypatch)
    try:
        assert not provider.entered.is_set()
        window.input.setPlainText("你好")
        window.send_message()

        assert provider.entered.wait(timeout=10.0), "请求未进入 provider"
        assert window.service.busy is True
        assert window.composer._busy is True
        assert window.composer.send.toolTip() == "停止"
        assert window.composer.send.property("busy") is True
        assert window.status.text() == "思考中…"
        assert pet.states == ["thinking"]
    finally:
        _abort_request(app, window, provider)
        window.close()
        app.processEvents()


def test_legacy_send_switches_composer_to_busy_stop_state(tmp_path, monkeypatch):
    """F6 回归（legacy）：与 modern 同构——忙态/停止按钮/桌宠思考态必须生效。"""
    from pet.chat import legacy_widgets as legacy_chat

    app, window, provider, pet = _gated_chat_window(legacy_chat, tmp_path, monkeypatch)
    try:
        window.input.setPlainText("你好")
        window.send_message()

        assert provider.entered.wait(timeout=10.0), "请求未进入 provider"
        assert window.service.busy is True
        assert window.composer._busy is True
        assert window.composer.send.text() == "停止"
        assert window.status.text() == "思考中…"
        assert pet.states == ["thinking"]
    finally:
        _abort_request(app, window, provider)
        window.close()
        app.processEvents()


def test_close_while_streaming_still_cancels_the_request(tmp_path, monkeypatch):
    """X3 修复只补「已完成未排空」的收尾，关窗取消在途生成这条行为不得变。"""
    from pet.chat import widgets as chat_widgets

    app, window, provider, pet = _gated_chat_window(chat_widgets, tmp_path, monkeypatch)
    try:
        window.show()
        app.processEvents()
        window.input.setPlainText("你好")
        window.send_message()
        assert provider.entered.wait(timeout=10.0), "请求未进入 provider"
        # busy 依赖 worker 线程调度（isRunning），慢 runner 上 entered 与 busy
        # 之间有一小段窗口，泵到可见再断言（CI 慢 runner 是本地数倍慢）
        assert _pump_until(app, lambda: window.service.busy), "发送后 service 未进忙态"

        window.close()
        assert _pump_until(app, lambda: not window.service.busy, timeout=30.0), "关窗未取消在途生成"
        assert _pump_until(app, lambda: window._active_request_id is None), "关窗后 request id 未复位"
        assert _pump_until(app, lambda: not window.composer._busy), "关窗后 composer 忙碌态未复位"
        assert all(m.role != "assistant" for m in window.session.messages)
        # 4.4.0 起关窗即销毁：在飞请求收尾之后窗口本体也不许留着（缓存单例已废）
        assert _pump_until(app, lambda: not _is_valid(window), timeout=30.0), "关窗后窗口未销毁"
    finally:
        _abort_request(app, window, provider)
        _close_if_alive(window)
        app.processEvents()


def test_quick_chat_send_shows_generating_hint(tmp_path, monkeypatch):
    """F6 同型回归（quick chat）：`_started` 此前因 id 过滤恒命中而形同死代码，
    气泡提示停在 `_send` 里写下的「思考中…」，永远切不到「生成中…」。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.service import ChatService
    from pet.config import Config
    from pet import quick_chat as quick_chat_mod

    app = QApplication.instance() or QApplication([])
    provider = _GatedChatProvider()
    service = ChatService(provider=provider)
    monkeypatch.setattr(quick_chat_mod, "ChatService", lambda parent=None: service)

    bubble = quick_chat_mod.QuickChatBubble(Config(tmp_path))
    try:
        bubble.input.setText("你好")
        bubble._send()
        assert provider.entered.wait(timeout=10.0), "请求未进入 provider"
        assert _pump_until(app, lambda: bubble.hint_label.text() == "生成中…"), (
            f"提示未切到生成中：{bubble.hint_label.text()!r}"
        )
    finally:
        _abort_request(app, bubble, provider)
        bubble.close()
        app.processEvents()


def test_close_during_typewriter_drain_saves_reply_and_resets(tmp_path):
    """X3 回归：模型已完成、worker 已回收、打字机仍在排空时关窗——
    `service.stop()` 是空操作且不会有 stopped 信号，必须先把已完成的回复按
    完成路径落库再复位；否则回复永远丢失，重开还是「生成中」+ 停止按钮。"""
    from PySide6.QtWidgets import QApplication

    from pet.chat.widgets import ChatWindow
    from pet.config import Config

    app = QApplication.instance() or QApplication([])
    window = ChatWindow(Config(tmp_path), "shenshen")
    window.show()
    app.processEvents()

    window.session.messages.append(ChatMessage("user", "提问"))
    window.store.save(window.session)
    window._bubble = window._add("assistant", "")
    window._controller.active_request_id = "request"
    window._controller._request_identity = (window.character_id, window.session.session_id)
    window._pending_output = "回复前半"      # 尚未排空
    window._pending_finish_text = "回复全文"  # 模型已完成
    window._typewriter_timer.start()
    assert window._typewriter_timer.isActive()
    session_id = window.session.session_id

    window.close()
    app.processEvents()

    # 1) 已完成的回复按完成路径落库（内存 + 磁盘）。写盘是异步的，先 flush。
    assert [m.content for m in window.session.messages] == ["提问", "回复全文"]
    assert window.store.flush() is True
    on_disk = json.loads(
        (window.store.root / "shenshen" / f"{session_id}.json").read_text(encoding="utf-8")
    )
    assert [m["content"] for m in on_disk["messages"]] == ["提问", "回复全文"]

    # 2) 状态复位：窗口对象上不再有残留的在途输出（销毁前已按完成路径收干净）
    assert window._pending_finish_text is None
    assert window._pending_output == ""
    assert window._active_request_id is None
    assert window.composer._busy is False
    assert not _is_valid(window), "关窗应销毁窗口（4.4.0 起不再是复用窗口）"

    # 3) 重开（每次都是新构造的窗口）：仍是就绪态而非「生成中」+ 停止按钮，
    #    且刚落库的回复在历史里看得到。
    reopened = ChatWindow(Config(tmp_path), "shenshen")
    reopened.show()
    app.processEvents()
    assert reopened.composer._busy is False
    assert reopened.status.text() == "就绪"
    assert [m.content for m in reopened.session.messages] == ["提问", "回复全文"]
    _close_if_alive(reopened)
    app.processEvents()


class _FailBackend:
    """keyring 的"没有可用后端"占位实现（`keyring.backends.fail.Keyring` 同形）。"""

    def get_password(self, service, ref):
        raise RuntimeError("NoKeyringError")

    def set_password(self, service, ref, value):
        raise RuntimeError("NoKeyringError")


def test_secret_store_counts_a_missing_backend_as_unavailable(caplog):
    """`import keyring` 成功但**后端不可用**时，`available` 必须是 False。

    两种占位后端的失败方式不一样：`keyring.backends.fail.Keyring` 的
    `get_password` / `set_password` 抛 ``NoKeyringError``；`null` 那个不抛异常、
    只是什么都不记（读回 ``None``）。两者都等于"存不了凭据"。
    此前 `available` 只看"模块 import 成功"，于是界面说"已保存"、重启后读空。
    """
    import logging as _logging

    from pet.chat import models as chat_models

    store = chat_models.SecretStore()

    class _FakeKeyring:
        @staticmethod
        def get_keyring():
            return type("Keyring", (), {"__module__": "keyring.backends.fail"})()

        @staticmethod
        def set_password(*_a, **_k):
            raise RuntimeError("NoKeyringError")

    store._keyring = _FakeKeyring
    store._usable = None
    with caplog.at_level(_logging.WARNING):
        assert store.available is False
        assert store.set("k", "v") is False
        assert store.get("k") == ""
    assert any("凭据存储不可用" in r.getMessage() for r in caplog.records), (
        "不可用要留一条日志（静默降级就是这个 bug 的成因）")


def test_secret_store_reports_a_working_backend_as_available():
    from pet.chat import models as chat_models

    store = chat_models.SecretStore()
    written = {}

    class _FakeKeyring:
        @staticmethod
        def get_keyring():
            return type("Keyring", (), {"__module__": "keyring.backends.Windows"})()

        @staticmethod
        def set_password(service, ref, value):
            written[ref] = value

        @staticmethod
        def get_password(service, ref):
            return written.get(ref, "")

    store._keyring = _FakeKeyring
    store._usable = None
    assert store.available is True
    assert store.set("k", "v") is True
    assert store.get("k") == "v"


def test_secret_store_keeps_a_third_party_backend_whose_name_mentions_fail():
    """类名里带 `fail` 的**合法第三方后端**不许被判成"没有钥匙串"（astra 第 13 轮）。

    旧判据扫名字子串（`"fail" not in low and "null" not in low`），于是一个叫
    `company.failover.Keyring` 的**可写**后端会被判成不可用——能存凭据的环境被
    判死，API Key 从此每次重启都要重填。判据只该认 keyring 自己的两个占位类。
    """
    from pet.chat import models as chat_models

    store = chat_models.SecretStore()
    written = {}

    class _ThirdPartyKeyring:
        @staticmethod
        def get_keyring():
            return type("Keyring", (), {"__module__": "company.failover"})()

        @staticmethod
        def set_password(service, ref, value):
            written[ref] = value

        @staticmethod
        def get_password(service, ref):
            return written.get(ref, "")

    store._keyring = _ThirdPartyKeyring
    store._usable = None
    assert store.available is True
    assert store.set("k", "v") is True
    assert store.get("k") == "v"


def test_secret_store_rejects_the_null_backend():
    """`keyring.backends.null.Keyring` 写进去不记任何东西，必须判不可用。

    它不抛异常、也不叫 `fail`——只按"能不能存"来判断会漏掉这一档。
    """
    from pet.chat import models as chat_models

    store = chat_models.SecretStore()

    class _NullKeyring:
        @staticmethod
        def get_keyring():
            return type("Keyring", (), {"__module__": "keyring.backends.null"})()

    store._keyring = _NullKeyring
    store._usable = None
    assert store.available is False


@pytest.mark.parametrize("module,name", [
    ("keyring.backends.Windows", "WinVaultKeyring"),
    ("keyring.backends.macOS", "Keyring"),
    ("keyring.backends.SecretService", "Keyring"),
    ("keyring.backends.kwallet", "DBusKeyring"),
    ("keyring.backends.libsecret", "Keyring"),
])
def test_secret_store_accepts_every_real_platform_backend(module, name):
    """三平台常见后端都必须是"可用"（别把判据收紧成只认 Windows）。

    注意这只证明**名称判据**不误杀，不证明各平台钥匙串实际可用——那要真机真后端。
    """
    from pet.chat import models as chat_models

    store = chat_models.SecretStore()

    class _PlatformKeyring:
        @staticmethod
        def get_keyring():
            return type(name, (), {"__module__": module})()

    store._keyring = _PlatformKeyring
    store._usable = None
    assert store.available is True


def test_secret_store_rejects_a_subclass_of_the_fail_backend():
    """`fail.Keyring` 的**子类**也要判不可用（类身份分支，不是全名分支）。

    keyring 的占位后端可能被继承/重导出到别的模块路径：全名匹配只看
    `keyring.backends.fail.Keyring`，换成 `myplugin.backends.FallbackKeyring` 就漏了。
    这一条走的是 `isinstance` 那条判据。
    """
    from keyring.backends import fail as fail_backend

    from pet.chat import models as chat_models

    subclass = type("FallbackKeyring", (fail_backend.Keyring,), {"__module__": "myplugin.backends"})
    store = chat_models.SecretStore()

    class _SubclassKeyring:
        @staticmethod
        def get_keyring():
            return subclass()

    store._keyring = _SubclassKeyring
    store._usable = None
    assert store.available is False


def test_secret_store_keeps_working_when_placeholder_modules_cannot_be_imported(monkeypatch):
    """用于比对的 keyring 占位模块导入不了时，不许顺手把合法后端判死。

    `_is_placeholder_backend` 在 import 失败时 `continue`，随后返回 False（非占位）——
    这条分支要钉住：反过来写成 "import 失败就当占位"，等于让所有环境都存不了凭据。
    """
    import importlib

    from pet.chat import models as chat_models
    from pet import secret_store

    real_import = importlib.import_module

    def _broken(name, *a, **kw):
        if name.startswith("keyring.backends."):
            raise ImportError("simulated missing placeholder module")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(secret_store.importlib, "import_module", _broken)
    store = chat_models.SecretStore()

    class _ThirdParty:
        @staticmethod
        def get_keyring():
            return type("Keyring", (), {"__module__": "acme.keyring"})()

    store._keyring = _ThirdParty
    store._usable = None
    assert store.available is True


def test_chat_package_still_exports_every_name_after_the_lazy_import_cut():
    """`pet/chat/__init__.py` 的 PEP 562 懒加载：导出面一个都不许少。

    这个包以前在顶层 `from .service import ChatService`，于是任何 `import pet.chat`
    都会把 `service → providers → agent_tools` 整条链拉起来（助手启动卡顿的第一刀，
    见 `docs/PR-REPORT-STARTUP-IMPORT-2026-10-30.md`）。改成 `__getattr__` 之后
    必须同时满足两件事，缺一条这条改动就是错的：

    1. `from pet.chat import <旧名字>` 的全部五个名字都拿得到，而且**就是**子模块里
       那一个对象（不是复制、不是替身、不是另一个同名类）；
    2. `import pet.chat` 本身**不**加载 service/providers——否则"懒加载"只是把
       同样的开销换了个写法。

    第二条放在子进程里验：本进程里别的用例早就把 `pet.chat.service` 导进来了，
    就地断言只会恒真。
    """
    import os
    import subprocess
    import sys

    import pet.chat.models as chat_models
    import pet.chat.service as chat_service

    namespace: dict[str, object] = {}
    exec(  # 要的正是真语句的 bytecode：IMPORT_NAME + IMPORT_FROM 走 __getattr__
        "from pet.chat import ChatService, ChatMessage, ChatSession, ChatSettings, ProviderConfig",
        namespace,
    )
    assert namespace["ChatService"] is chat_service.ChatService
    for name in ("ChatMessage", "ChatSession", "ChatSettings", "ProviderConfig"):
        assert namespace[name] is getattr(chat_models, name), name

    probe = (
        "import sys\n"
        "import pet.chat\n"
        "heavy = [m for m in ('pet.chat.service', 'pet.chat.providers', 'pet.chat.agent_tools')"
        " if m in sys.modules]\n"
        "assert not heavy, heavy\n"
    )
    root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(root),
        capture_output=True,
        text=True,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"},
    )
    assert proc.returncode == 0, proc.stderr
