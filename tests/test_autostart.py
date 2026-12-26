# -*- coding: utf-8 -*-
"""开机自启模块测试（Windows 变体隔离 / 值归属 / Linux XDG autostart 分支）。"""

import ast
import logging
import sys
from pathlib import Path

import pytest

from pet import autostart as autostart_mod
from pet import platform_facts, uninstall_cleanup
from pet.config import Config

ROOT = Path(__file__).resolve().parents[1]


class FakeWinreg:
    """极简 winreg 替身：用 dict 模拟 HKCU Run 值，验证变体互不影响。"""

    HKEY_CURRENT_USER = object()
    KEY_SET_VALUE = 1
    REG_SZ = 1

    def __init__(self):
        self.values = {}

    def OpenKey(self, root, subkey, reserved=0, access=0):
        return self

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def QueryValueEx(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        return self.values[name], 1

    def SetValueEx(self, key, name, reserved, value_type, value):
        self.values[name] = value

    def DeleteValue(self, key, name):
        if name not in self.values:
            raise FileNotFoundError(name)
        del self.values[name]


def _force_win(monkeypatch):
    monkeypatch.setattr(platform_facts, "is_windows", lambda: True)
    monkeypatch.setattr(platform_facts, "is_macos", lambda: False)
    monkeypatch.setattr(platform_facts, "is_linux", lambda: False)
    fake = FakeWinreg()
    # Linux/macOS 模块不会自动 import winreg，用 raising=False 补挂测试替身。
    monkeypatch.setattr(autostart_mod, "winreg", fake, raising=False)
    return fake


def test_windows_autostart_variants_do_not_affect_each_other(monkeypatch):
    fake = _force_win(monkeypatch)
    monkeypatch.setattr(autostart_mod, "VALUE_NAME", "dsh-pet-standalone-webm")

    assert autostart_mod.enable() is True
    assert "dsh-pet-standalone-webm" in fake.values
    assert autostart_mod.is_enabled() is True

    # 切到 Chat 变体再开启：不应清掉无 Chat 版的自启
    monkeypatch.setattr(autostart_mod, "VALUE_NAME", "dsh-pet-standalone-webm-chat")
    assert autostart_mod.enable() is True
    assert "dsh-pet-standalone-webm" in fake.values
    assert "dsh-pet-standalone-webm-chat" in fake.values

    # 关闭 Chat 版：无 Chat 版必须保留
    assert autostart_mod.disable() is True
    assert "dsh-pet-standalone-webm-chat" not in fake.values
    assert "dsh-pet-standalone-webm" in fake.values

    # is_enabled 只认当前变体自己的值
    assert autostart_mod.is_enabled() is False
    monkeypatch.setattr(autostart_mod, "VALUE_NAME", "dsh-pet-standalone-webm")
    assert autostart_mod.is_enabled() is True


def test_cleanup_stale_entries_removes_only_missing_paths(monkeypatch, tmp_path):
    fake = _force_win(monkeypatch)
    existing_dir = tmp_path / "existing"
    existing_dir.mkdir()
    existing_exe = existing_dir / "dsh-pet.exe"
    existing_exe.write_bytes(b"MZ")
    missing_dir = tmp_path / "deleted"
    missing_exe = missing_dir / "dsh-pet.exe"

    fake.values = {
        "dsh-pet-standalone-webm": (
            f'cmd /c start "" /D "{existing_dir}" "{existing_exe}"'
        ),
        "dsh-pet-standalone-webm-chat": (
            f'cmd /c start "" /D "{missing_dir}" "{missing_exe}"'
        ),
    }

    removed = autostart_mod.cleanup_stale_entries()

    assert removed == 1
    assert "dsh-pet-standalone-webm" in fake.values
    assert "dsh-pet-standalone-webm-chat" not in fake.values


def _force_linux(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(platform_facts, "is_windows", lambda: False)
    monkeypatch.setattr(platform_facts, "is_macos", lambda: False)
    monkeypatch.setattr(platform_facts, "is_linux", lambda: True)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))


def test_linux_enable_writes_desktop_file(monkeypatch, tmp_path: Path):
    _force_linux(monkeypatch, tmp_path)
    desktop = tmp_path / "autostart" / f"{autostart_mod.PLIST_LABEL}.desktop"
    assert not desktop.exists()
    assert autostart_mod.is_enabled() is False

    assert autostart_mod.enable() is True
    assert desktop.exists()
    assert autostart_mod.is_enabled() is True
    content = desktop.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in content
    assert "Type=Application" in content
    assert content.startswith("Exec=") or "\nExec=" in content
    assert "Terminal=false" in content


def test_linux_disable_removes_desktop_file(monkeypatch, tmp_path: Path):
    _force_linux(monkeypatch, tmp_path)
    assert autostart_mod.enable() is True
    assert autostart_mod.disable() is True
    assert autostart_mod.is_enabled() is False
    desktop = tmp_path / "autostart" / f"{autostart_mod.PLIST_LABEL}.desktop"
    assert not desktop.exists()


# ------------------------------------------------ 自启值归属（D4.3 卸载误删事故）
#
# 事故：HKCU Run 的值名取自 ``APP_DIR_NAME``，与"谁装的"无关——用测试身份装的包
# 会写同名值；卸载清理按值名删，于是把**真实安装**的同名值删掉了（证据
# ``evidence/45/d43-install-accept.md`` §7）。契约：删除前必须校验值数据指向
# **本次安装目录**；指向别处/判不出一律保留（宁可留一个自启项，也不误删别人的）。
#
# 本段是这条契约的唯一守卫：下面每条用例对应契约的一行，删用例等于放宽契约。

VALUE = "dsh-pet-standalone-webm-chat"
EXE_NAME = "dsh-pet-standalone-webm-chat.exe"


def _install_tree(base: Path, label: str) -> tuple[Path, Path]:
    """造一个"安装"：安装目录 + 该目录里的启动 exe。"""
    root = base / label / VALUE
    root.mkdir(parents=True)
    exe = root / EXE_NAME
    exe.write_bytes(b"MZ")
    return root, exe


def _force_install(monkeypatch, root: Path | None) -> None:
    """把"本次安装目录"钉到用例的临时目录，不去读真实的 ``sys.executable``。"""
    monkeypatch.setattr(autostart_mod, "install_dir", lambda: root, raising=False)


def _put_value(monkeypatch, fake, command) -> None:
    monkeypatch.setattr(autostart_mod, "VALUE_NAME", VALUE)
    fake.values[VALUE] = command


def _install_value(monkeypatch, fake, tmp_path, label: str = "本次 安装"):
    root, exe = _install_tree(tmp_path, label)
    _force_install(monkeypatch, root)
    return root, exe


# 值数据的各种合法书写形态：都指向本安装目录，都必须判成"本安装"。
_SHAPES = {
    "标准形态": lambda root, exe: f'cmd /c start "" /D "{root}" "{exe}" --slot 0',
    "带参数尾部": lambda root, exe: (
        f'cmd /c start "" /D "{root}" "{exe}" --slot 0 --uninstall-cleanup'
    ),
    "正斜杠": lambda root, exe: (
        f'cmd /c start "" /D "{root.as_posix()}" "{exe.as_posix()}" --slot 0'
    ),
    "斜杠混用": lambda root, exe: f'cmd /c start "" /D "{root.as_posix()}" "{exe}" --slot 0',
    "末尾分隔符": lambda root, exe: f'cmd /c start "" /D "{root}\\" "{exe}" --slot 0',
    "大小写不同": lambda root, exe: f'cmd /c start "" /D "{root}" "{exe}"'.upper()
    + " --slot 0",
    "只有 exe 无 /D": lambda root, exe: f'"{exe}" --slot 0',
}


def test_disable_deletes_the_value_that_points_at_this_install(monkeypatch, tmp_path):
    """指向本安装目录 → 删（正对照：不删就等于"关不掉自启"）。"""
    fake = _force_win(monkeypatch)
    _root, exe = _install_value(monkeypatch, fake, tmp_path)
    _put_value(monkeypatch, fake, f'cmd /c start "" /D "{exe.parent}" "{exe}" --slot 0')

    assert autostart_mod.disable() is True
    assert VALUE not in fake.values


def test_disable_keeps_the_value_that_points_at_another_install(monkeypatch, tmp_path, caplog):
    """同名值指向**另一个安装** → 不删，并留一条可诊断日志（事故复现）。"""
    fake = _force_win(monkeypatch)
    _mine, _mine_exe = _install_value(monkeypatch, fake, tmp_path, "沙箱 安装")
    other, other_exe = _install_tree(tmp_path, "真实 安装")
    command = f'cmd /c start "" /D "{other}" "{other_exe}" --slot 0'
    _put_value(monkeypatch, fake, command)

    with caplog.at_level(logging.WARNING, logger="pet.autostart"):
        # 别人的自启项不归本次卸载管：这不算"清理失败"（否则卸载会报错并弹窗）
        assert autostart_mod.disable() is True

    assert fake.values[VALUE] == command, "另一个安装的自启项必须原样保留"
    message = caplog.text
    assert "属于另一个安装" in message
    assert "真实 安装" in message, f"日志要写明是谁的：{message}"


@pytest.mark.parametrize("shape", list(_SHAPES))
def test_disable_recognises_this_install_through_command_shapes(monkeypatch, tmp_path, shape):
    """引号/参数尾部/斜杠/大小写/末尾分隔符的差异不影响归属判定。"""
    fake = _force_win(monkeypatch)
    root, exe = _install_value(monkeypatch, fake, tmp_path)
    _put_value(monkeypatch, fake, _SHAPES[shape](root, exe))

    assert autostart_mod.disable() is True
    assert VALUE not in fake.values, f"{shape} 形态被误判成「不是本安装」"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 8.3 短路径 API 仅 Windows")
def test_disable_recognises_this_install_through_short_path(monkeypatch, tmp_path):
    """8.3 短名（``DS3FAC~1`` 形态）与长名等价——注册表里两种都可能出现。"""
    import ctypes

    fake = _force_win(monkeypatch)
    root, exe = _install_value(monkeypatch, fake, tmp_path)

    def short(path: Path) -> str:
        buffer = ctypes.create_unicode_buffer(1024)
        if not ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024):
            return ""
        return buffer.value

    short_root, short_exe = short(root), short(exe)
    if not short_root or not short_exe or short_exe == str(exe):
        pytest.skip("本机文件系统不提供 8.3 短名（无法构造这一形态）")  # pragma: no cover

    _put_value(monkeypatch, fake, f'cmd /c start "" /D "{short_root}" "{short_exe}" --slot 0')
    assert autostart_mod.disable() is True
    assert VALUE not in fake.values


def test_disable_is_idempotent_when_the_value_is_absent(monkeypatch, tmp_path, caplog):
    """值不存在 → 视为成功（幂等），不当成失败、不记警告。"""
    fake = _force_win(monkeypatch)
    _install_value(monkeypatch, fake, tmp_path)
    monkeypatch.setattr(autostart_mod, "VALUE_NAME", VALUE)
    assert VALUE not in fake.values

    with caplog.at_level(logging.WARNING, logger="pet.autostart"):
        assert autostart_mod.disable() is True
    assert caplog.text == ""


@pytest.mark.parametrize(
    "data",
    ["", "   ", 12345, b"MZ", "notepad.exe", "cmd /c start", None],
    ids=["空串", "空白", "整数", "字节", "裸文件名", "只有动词", "None"],
)
def test_disable_keeps_value_whose_data_cannot_be_parsed(monkeypatch, tmp_path, caplog, data):
    """数据解析不出可信路径 → 不删，记录并保留（fail-safe：宁可留也不误删）。"""
    fake = _force_win(monkeypatch)
    _install_value(monkeypatch, fake, tmp_path)
    _put_value(monkeypatch, fake, data)

    with caplog.at_level(logging.WARNING, logger="pet.autostart"):
        assert autostart_mod.disable() is True

    assert fake.values[VALUE] == data, "判不出的值必须原样保留"
    assert "无法解析" in caplog.text


def test_uninstall_cleanup_record_explains_the_kept_foreign_value(
    monkeypatch, tmp_path, capsys
):
    """卸载留痕文件里要看得到"为什么没删"：冻结入口没有控制台，logging 等于消失。"""
    fake = _force_win(monkeypatch)
    _install_value(monkeypatch, fake, tmp_path, "沙箱 安装")
    other, other_exe = _install_tree(tmp_path, "真实 安装")
    command = f'cmd /c start "" /D "{other}" "{other_exe}" --slot 0'
    _put_value(monkeypatch, fake, command)
    # hooks / 桥接插件是全局共享状态，这里一律按"别的实例还在用"跳过，
    # 本用例只测自启那一步的留痕（不碰 ~/.claude 与真实桥接目录）。
    monkeypatch.setattr(uninstall_cleanup, "other_instances_use_agent", lambda cfg, key: True)

    config = Config(base=tmp_path / "配置")
    assert uninstall_cleanup.main(config=config) == 0

    output = capsys.readouterr().out
    record = (config.dir / uninstall_cleanup.RESULT_LOG_NAME).read_text(encoding="utf-8")
    for text in (output, record):
        assert "属于另一个安装" in text
        assert "真实 安装" in text
    assert fake.values[VALUE] == command


@pytest.mark.parametrize("where", ["兄弟安装", "安装目录的上级", "已不存在的目录"])
def test_disable_keeps_values_that_point_outside_this_install(monkeypatch, tmp_path, where):
    """否定对照：兄弟安装 / 上级目录 / 已不存在的目录都不是"本次安装目录"。"""
    fake = _force_win(monkeypatch)
    root, _exe = _install_value(monkeypatch, fake, tmp_path)
    if where == "兄弟安装":
        other, other_exe = _install_tree(tmp_path, "另一个 安装")
        command = f'cmd /c start "" /D "{other}" "{other_exe}" --slot 0'
    elif where == "安装目录的上级":
        command = f'cmd /c start "" /D "{root.parent}" "{root.parent}\\other.exe" --slot 0'
    else:
        gone = tmp_path / "已经删掉的安装"
        command = f'cmd /c start "" /D "{gone}" "{gone}\\dsh-pet.exe" --slot 0'
    _put_value(monkeypatch, fake, command)

    assert autostart_mod.disable() is True
    assert fake.values[VALUE] == command


def test_disable_keeps_the_value_when_this_install_cannot_be_determined(monkeypatch, tmp_path):
    """判不出"本次安装目录"时一律保留（fail-safe：判不出不等于可以删）。"""
    fake = _force_win(monkeypatch)
    _root, exe = _install_tree(tmp_path, "本次 安装")
    _force_install(monkeypatch, None)
    command = f'cmd /c start "" /D "{exe.parent}" "{exe}" --slot 0'
    _put_value(monkeypatch, fake, command)

    assert autostart_mod.disable() is True
    assert fake.values[VALUE] == command


# --------------------------------------------------------------- 结构守卫

def _top_level_functions(path: Path) -> dict[str, ast.FunctionDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def _called_names(node) -> set[str]:
    """函数体里按名字调用的函数（``foo(...)`` / ``mod.foo(...)`` 都算）。"""
    names = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            func = child.func
            if isinstance(func, ast.Name):
                names.add(func.id)
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names


def test_only_one_run_value_delete_path_and_it_is_ownership_gated():
    """禁止"仅按值名删 Run 值"的实现路径（D4.3 事故的结构守卫）。

    三道断言，缺一道就会让事故重新长回来：
    ① 整个 ``pet/`` 只有一处 ``winreg.DeleteValue``，且在唯一原语里；
    ② 该原语的调用点被钉死（新增一条删除路径必须先在这里登记并带上数据判据）；
    ③ ``disable`` 里那次删除必须发生在"归属 = 本次安装"的分支内，且判定先于删除。
    """
    deletes = []
    for path in sorted((ROOT / "pet").rglob("*.py")):
        if "DeleteValue" not in path.read_text(encoding="utf-8"):
            continue
        rel = path.relative_to(ROOT).as_posix()
        for name, function in _top_level_functions(path).items():
            for node in ast.walk(function):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "DeleteValue"
                ):
                    deletes.append((rel, name))

    assert deletes == [("pet/autostart.py", "_delete_run_value")], (
        "Run 值的删除只许走 pet/autostart.py::_delete_run_value 这一个入口"
        f"（实际：{deletes}）"
    )

    functions = _top_level_functions(ROOT / "pet" / "autostart.py")
    callers = sorted(
        name for name, function in functions.items() if "_delete_run_value" in _called_names(function)
    )
    assert callers == ["cleanup_stale_entries", "disable"], (
        "新增删除路径必须先在这里登记，并证明它带了值数据判据"
        f"（实际调用方：{callers}）"
    )

    disable = functions["disable"]
    delete_calls = [
        node
        for node in ast.walk(disable)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_delete_run_value"
    ]
    assert len(delete_calls) == 1, "disable 只许有一个删除点"
    delete_line = delete_calls[0].lineno

    assert "run_value_verdict" in _called_names(disable), (
        "disable 必须先判定自启值归属，再决定删不删"
    )
    verdict_lines = [
        node.lineno
        for node in ast.walk(disable)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "run_value_verdict"
    ]
    assert min(verdict_lines) < delete_line, "判定必须在删除之前"

    gated = [
        node
        for node in ast.walk(disable)
        if isinstance(node, ast.If)
        and node.lineno <= delete_line <= (node.end_lineno or node.lineno)
        and "OWN" in ast.dump(node.test)
    ]
    assert gated, "删除必须写在`归属 == 本次安装`的分支里（裸删就是事故本身）"

    # 另一条删除路径（启动时的失效项清理）也必须有数据判据把门，不许只看值名。
    stale = functions["cleanup_stale_entries"]
    assert "_win_command_target_exists" in _called_names(stale)
    stale_delete = [
        node
        for node in ast.walk(stale)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_delete_run_value"
    ]
    assert stale_delete, "失效项清理必须走同一个删除原语"
    stale_guard_lines = [
        node.lineno
        for node in ast.walk(stale)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_win_command_target_exists"
    ]
    assert min(stale_guard_lines) < stale_delete[0].lineno
