# -*- coding: utf-8 -*-
"""#367 气泡独立鼠标穿透（``bubble_click_through``）。

现象：气泡平时只设 Qt 的 ``WA_TransparentForMouseEvents``，那只影响 **Qt 内部派发**；
顶层窗口照样参与系统命中测试，于是气泡那块矩形把点击吃掉——用户点桌面图标/别的
窗口时"掉"在气泡上（气泡本身又什么都不做）。真正让点击穿透的是原生扩展样式位
``WS_EX_TRANSPARENT``（Windows），本项把它接到气泡上。

判据分三层，**不许只测 Python 属性**：

1. **真实平台样式位**：``QT_QPA_PLATFORM=windows`` 子进程里读 ``GetWindowLongW(hwnd,
   GWL_EXSTYLE)``，开/关两个方向都要真的变；
2. **真实事件穿透**：同一子进程里用 ``WindowFromPoint``（Win32 的命中测试入口，它跳过
   带 ``WS_EX_TRANSPARENT`` 的窗口）证明开启后点落在**下层窗口**上、关闭时落回气泡；
3. **降级与零开销**：非 Windows 走 `_NATIVE_CLICK_THROUGH is None` 这条真分支（不崩、
   不假装生效），默认关时一次系统调用都不做。

子进程只为了钉平台插件：整套用例在 offscreen 下也要绿（那时 Windows 腿显式 skip，
降级腿照跑）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QRect  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
WINDOWS = sys.platform == "win32"

# 子进程探针：真 ``windows`` 平台插件 + 真 Win32 读样式位 / 真命中测试。
_WINDOWS_PROBE = r'''
import ctypes, json
from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

user32 = ctypes.windll.user32
GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def transparent(hwnd):
    return bool(int(user32.GetWindowLongW(int(hwnd), GWL_EXSTYLE)) & WS_EX_TRANSPARENT)


def hits(hwnd, bubble):
    center = bubble.mapToGlobal(bubble.rect().center())
    got = int(user32.WindowFromPoint(POINT(int(center.x()), int(center.y()))))
    return got == int(hwnd)


app = QApplication.instance() or QApplication([])
from pet.platform_win import _set_windows_click_through
from pet.speech_bubble import PetSpeechBubble

anchor = QRect(600, 600, 120, 200)
out = {"platform": QApplication.platformName()}
bubble = PetSpeechBubble()
bubble.show_text("穿透探针", anchor, 60000)
for _ in range(8):
    app.processEvents()
hwnd = int(bubble.winId())
out["transparent_default"] = transparent(hwnd)
out["hit_default"] = hits(hwnd, bubble)

bubble.set_click_through(True)
out["transparent_enabled"] = transparent(hwnd)
out["hit_enabled"] = hits(hwnd, bubble)

# 外部把位清掉 = 原生窗被重建后扩展样式没了的形状；再走一次显示周期。
_set_windows_click_through(hwnd, False)
out["transparent_cleared"] = transparent(hwnd)
bubble.hide()
app.processEvents()
bubble.show()
for _ in range(8):
    app.processEvents()
out["transparent_after_show"] = transparent(int(bubble.winId()))

# 交互气泡（带按钮）期间必须强制撤穿透，否则按钮点不到。
bubble.show_text("要你点一下", anchor, buttons=[("好", lambda: None)])
for _ in range(8):
    app.processEvents()
out["transparent_interactive"] = transparent(int(bubble.winId()))
out["hit_interactive"] = hits(int(bubble.winId()), bubble)

# 收起交互气泡（dismiss → _teardown_interactive）后按设置恢复穿透。
bubble.dismiss()
app.processEvents()
out["transparent_after_dismiss"] = transparent(int(bubble.winId()))

bubble.show_text("普通气泡", anchor)
for _ in range(8):
    app.processEvents()
out["transparent_after_interactive"] = transparent(int(bubble.winId()))

bubble.set_click_through(False)
out["transparent_disabled"] = transparent(int(bubble.winId()))
out["hit_disabled"] = hits(int(bubble.winId()), bubble)

bubble.dismiss()
app.processEvents()
print("PROBE" + json.dumps(out))
'''

# 降级探针：把平台事实伪造为 POSIX（``os.name`` + ``sys.platform``）后再 import
# 气泡模块 = 非 Windows 的真分支。两个都要换：平台门读的是
# ``pet.platform_facts.is_windows()``（判据是 ``sys.platform``，F5 收口后单源），
# 只换 ``os.name`` 挡不住它。
# 只做到 import 层（``os.name`` 被换掉之后 Qt 起不了 QApplication，实测 0xC0000409）：
# 这里要证明的是"Win32 那半截根本没被拉进来"，行为层的降级由同文件的
# ``test_unsupported_branch_never_calls_into_win32`` 在真 QApplication 上跑同一条分支。
_POSIX_PROBE = r'''
import json
import sys
import PySide6.QtWidgets  # 先让 Qt 正常加载（它自己按 os.name 找 DLL）
import ctypes            # CPython 的 ctypes 在 import 期就按 os.name 分派后端
import ctypes.util       # （nt→LoadLibrary / posix→dlopen）。这两行必须在伪造
                         # os.name 之前导完：否则拿 Windows 构建的 _ctypes.pyd 去走
                         # posix 分支 ⇒ ImportError: cannot import name 'dlopen'；
                         # 只导 ctypes 不导 ctypes.util 也照样炸（util.py→shutil.py
                         # →import posix）。谎话挡住的只是平台门，不是解释器自举。
import os
os.name = "posix"
sys.platform = "linux"   # 平台事实的唯一判据（pet.platform_facts.is_windows）
import pet.speech_bubble as bubble_mod
print("PROBE" + json.dumps({
    "native_is_none": bubble_mod._NATIVE_CLICK_THROUGH is None,
    "platform_win_imported": "pet.platform_win" in sys.modules,
}))
'''


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _anchor() -> QRect:
    return QRect(420, 460, 220, 260)


def _run_probe(code: str, platform: str) -> dict:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = platform
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"探针失败：\n{result.stdout}\n{result.stderr}"
    for line in result.stdout.splitlines():
        if line.startswith("PROBE"):
            return json.loads(line[len("PROBE"):])
    raise AssertionError(f"探针没有输出结果行：\n{result.stdout}\n{result.stderr}")


# ---------------------------------------------------------------- 真平台（Windows）
@pytest.mark.skipif(not WINDOWS, reason="WS_EX_TRANSPARENT 是 Windows 原生扩展样式位，本平台没有这一位")
def test_click_through_sets_the_real_window_style_bit_and_lets_clicks_through():
    """真 ``windows`` 平台：开/关都改真的扩展样式位，命中测试真的穿过气泡。"""
    out = _run_probe(_WINDOWS_PROBE, "windows")
    assert out["platform"] == "windows"
    # 默认关：位不在，点落在气泡自己身上（= 今天的行为，气泡挡住下面的窗口）
    assert out["transparent_default"] is False
    assert out["hit_default"] is True
    # 开：位真的置上，命中测试穿到下层窗口
    assert out["transparent_enabled"] is True
    assert out["hit_enabled"] is False
    # 关：位真的撤掉，点又落回气泡
    assert out["transparent_disabled"] is False
    assert out["hit_disabled"] is True


@pytest.mark.skipif(not WINDOWS, reason="同上：需要 Windows 原生样式位")
def test_show_replays_the_style_bit_after_it_is_lost():
    """原生窗重建（扩展样式丢失）后，下一次显示要把它补回来。"""
    out = _run_probe(_WINDOWS_PROBE, "windows")
    assert out["transparent_cleared"] is False
    assert out["transparent_after_show"] is True


@pytest.mark.skipif(not WINDOWS, reason="同上：需要 Windows 原生样式位")
def test_interactive_bubble_is_really_clickable_again():
    """交互气泡期间位被撤掉（点落回气泡，按钮可点），收起后恢复穿透。"""
    out = _run_probe(_WINDOWS_PROBE, "windows")
    assert out["transparent_interactive"] is False
    assert out["hit_interactive"] is True
    assert out["transparent_after_dismiss"] is True
    assert out["transparent_after_interactive"] is True


# ---------------------------------------------------------------- 非 Windows 降级
def test_unsupported_platform_never_imports_the_win32_helper():
    """非 Windows 的真分支（``os.name == "posix"``）：Win32 那半截根本不被拉进来。"""
    out = _run_probe(_POSIX_PROBE, "windows")
    assert out["native_is_none"] is True
    assert out["platform_win_imported"] is False


def test_unsupported_branch_never_calls_into_win32(monkeypatch):
    """不支持时 `_NATIVE_CLICK_THROUGH` 为 None：一次原生调用都不许发生，也不假装生效。"""
    import pet.speech_bubble as bubble_mod

    monkeypatch.setattr(bubble_mod, "_NATIVE_CLICK_THROUGH", None)
    _qapp()
    bubble = bubble_mod.PetSpeechBubble()
    try:
        assert bubble.click_through_supported() is False
        bubble.set_click_through(True)          # 不许抛
        assert bubble.click_through is True      # 偏好照记
        assert bubble.native_click_through is False   # 但不假装已生效
        bubble.show_text("不给位", _anchor(), 500)
        _qapp().processEvents()
        assert bubble.isVisible() is True        # 气泡照常显示，不因为不支持就罢工
        assert bubble.native_click_through is False
        bubble.set_click_through(False)
        assert bubble.native_click_through is False
    finally:
        bubble.dismiss()
        _qapp().processEvents()


# ---------------------------------------------------------------- 调用序列 / 零开销
def test_default_off_makes_zero_native_calls(monkeypatch):
    """默认关（出厂值）：整条显示链路一次系统调用都不做——与加这一项之前逐调用一致。"""
    import pet.speech_bubble as bubble_mod

    calls: list[tuple[int, bool]] = []
    monkeypatch.setattr(bubble_mod, "_NATIVE_CLICK_THROUGH",
                        lambda hwnd, on: calls.append((int(hwnd), bool(on))) or True)
    _qapp()
    bubble = bubble_mod.PetSpeechBubble()
    try:
        bubble.set_click_through(False)   # 宿主无条件下发默认值
        bubble.show_text("默认关", _anchor(), 400)
        _qapp().processEvents()
        bubble.show_text("交互一下", _anchor(), buttons=[("好", lambda: None)])
        _qapp().processEvents()
        bubble.dismiss()
        bubble.show_text("再来一次", _anchor(), 400)
        _qapp().processEvents()
        assert calls == []
    finally:
        bubble.dismiss()
        _qapp().processEvents()


def test_enable_disable_sequence_and_interactive_suspension(monkeypatch):
    """开启后的下发序列：想开就置位 → 交互气泡撤位 → 收起后恢复；同值不重发。"""
    import pet.speech_bubble as bubble_mod

    calls: list[bool] = []

    def _record(hwnd, on):
        calls.append(bool(on))
        return True

    def _transitions(values: list[bool]) -> list[bool]:
        """去掉"同一状态的重放"（每次上屏都会确认一次），只留真实状态切换。"""
        out: list[bool] = []
        for value in values:
            if not out or out[-1] != value:
                out.append(value)
        return out

    monkeypatch.setattr(bubble_mod, "_NATIVE_CLICK_THROUGH", _record)
    _qapp()
    bubble = bubble_mod.PetSpeechBubble()
    try:
        bubble.set_click_through(True)
        assert calls == []          # 还没上屏：不为了一个样式位提前建原生窗
        bubble.show_text("普通气泡", _anchor(), 60000)
        _qapp().processEvents()
        assert _transitions(calls) == [True]
        bubble.show_text("要你点一下", _anchor(), buttons=[("好", lambda: None)])
        _qapp().processEvents()
        assert _transitions(calls) == [True, False]
        bubble.dismiss()
        _qapp().processEvents()
        assert _transitions(calls) == [True, False, True]
        bubble.show_text("普通气泡", _anchor(), 60000)
        _qapp().processEvents()
        assert _transitions(calls) == [True, False, True]
        # 再设成同一个值：状态没变，不许再下发（稳态零系统调用）
        before = len(calls)
        bubble.set_click_through(True)
        assert len(calls) == before
    finally:
        bubble.dismiss()
        _qapp().processEvents()


# ---------------------------------------------------------------- 配置
def test_config_default_is_off_and_round_trips(tmp_path):
    """新键默认关；写读往返一致；手写脏值按项目既有布尔口径归一（不误开）。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    assert config.get("bubble_click_through") is False
    config.set("bubble_click_through", True)
    assert config.save() is True
    assert Config(base=tmp_path).get("bubble_click_through") is True

    other = Config(base=tmp_path)
    other.set("bubble_click_through", "false")
    assert other.get("bubble_click_through") is False
    other.set("bubble_click_through", "true")
    assert other.get("bubble_click_through") is True
    # 非 bool / 非布尔字符串一律回落默认（与本仓库其它布尔键同一条口径）
    other.set("bubble_click_through", 1)
    assert other.get("bubble_click_through") is False


def test_config_reload_picks_up_an_external_change(tmp_path):
    """reload 白名单里有它（另一个进程改了之后主进程要跟得上）。"""
    from pet.config import Config

    config = Config(base=tmp_path)
    assert config.get("bubble_click_through") is False
    external = Config(base=tmp_path)
    external.set("bubble_click_through", True)
    assert external.save() is True

    assert config.get("bubble_click_through") is False
    assert config.reload() is True
    assert config.get("bubble_click_through") is True


# ---------------------------------------------------------------- 宿主下发
def _shell(tmp_path, values):
    from tests.test_sprite_menu_facade import _make_shell

    return _make_shell(tmp_path, values)


def test_overlay_host_injects_the_setting_into_every_bubble(tmp_path):
    """overlay：主气泡与子宠气泡都跟着全局键走（配置热改走既有 refresh 扇出）。"""
    from pet.speech_bubble import PetSpeechBubble

    shell, _ = _shell(tmp_path, {"bubble_click_through": True})
    bubble = PetSpeechBubble()
    shell._bubble_follower.bubble = bubble
    try:
        shell.refresh_settings()
        assert bubble.click_through is True

        shell._config.set("bubble_click_through", False)
        shell.refresh_settings()
        assert bubble.click_through is False
    finally:
        shell._bubble_follower.close()
        shell.overlay.close()
        shell._delete_runtime_marker()


def test_overlay_host_tolerates_bubbles_without_the_setter(tmp_path):
    """测试替身气泡没有 set_click_through：下发布必须防御，不许把无关用例打红。"""
    class _Stub:
        pass

    shell, _ = _shell(tmp_path, {"bubble_click_through": True})
    shell._bubble_follower.bubble = _Stub()
    try:
        shell.refresh_settings()  # 不抛即为通过
    finally:
        shell._bubble_follower.close()
        shell.overlay.close()
        shell._delete_runtime_marker()


def test_legacy_window_injects_at_construction_and_on_refresh(tmp_path):
    """legacy 单窗：构造期读一次，``refresh_pet_settings`` 再下发（设置保存后即生效）。"""
    from pet.config import Config
    from tests.pet_window_fakes import make_pet_window

    config = Config(base=tmp_path)
    config.set("bubble_click_through", True)
    win = make_pet_window(tmp_path, config=config)
    try:
        assert win._speech_bubble.click_through is True
        config.set("bubble_click_through", False)
        win.refresh_pet_settings()
        assert win._speech_bubble.click_through is False
    finally:
        win.close()
        _qapp().processEvents()


# ---------------------------------------------------------------- 设置页
def _dialog(tmp_path):
    import pet.modern_settings_dialog as settings_mod
    from pet.config import Config

    _qapp()
    return settings_mod.ModernSettingsDialog(Config(base=tmp_path), include_ai=True)


def test_settings_row_exists_and_matches_the_platform_capability(tmp_path, monkeypatch):
    """控件恒创建（SettingRow 不接受 None）：非 Windows 置灰 + tooltip，绝不隐藏。"""
    from pet.modern_settings_dialog import SettingRow

    dialog = _dialog(tmp_path)
    try:
        row = dialog.findChild(SettingRow, "settingRow_bubble_click_through")
        assert row is not None, "设置页缺少「气泡鼠标穿透」这一行"
        assert row.control is dialog.bubble_click_through_check
        assert dialog.bubble_click_through_check.isEnabled() is WINDOWS
        if not WINDOWS:
            assert dialog.bubble_click_through_check.toolTip().strip() != ""
    finally:
        dialog.close()
        _qapp().processEvents()


def test_settings_save_writes_the_key(tmp_path):
    """保存链真的写回这一键（行键与配置键同名）。"""
    dialog = _dialog(tmp_path)
    try:
        dialog.bubble_click_through_check.setChecked(True)
        assert dialog._write_config() is True
        assert dialog.config.get("bubble_click_through") is True
    finally:
        dialog.close()
        _qapp().processEvents()
