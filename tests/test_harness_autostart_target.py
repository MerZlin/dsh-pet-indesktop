# -*- coding: utf-8 -*-
"""issue #352：「随桌宠启动 dsh」的自启目标行为要说实话（如实文案 + 行为不变）。

issue 报的现象：把「自启目标」设成「dsh web 界面」再重启桌宠，只有后台服务起来，
页面不会打开——与选「仅 dsh 服务」没有区别；而设置页说明写着「也可以显式选择
打开 web 界面」，注释也说 web 是「显式要界面」。**文案承诺了实现做不到的事。**

主线裁定（`docs/ISSUE-TRIAGE-2026-10-25.md` §B-4）走「如实文案 + 行为一致」：
不悄悄把自启改成开机弹浏览器（那会在用户没同意的时候抢焦点），只把哪条路真正
会打开界面写清楚。本文件因此有两组用例，缺一组就会退化成"改文案时顺手改了行为"
或者"行为改了文案没跟上"：

1. **行为守卫**（改动前后都应绿）：自启这条路（``AppShell._maybe_autostart_harness``）
   对四个目标一律传 ``open_browser=False``，实现上确实不开页面；手动菜单那条路不
   传 ``open_browser``（默认 True，会开页面）；桌面端目标不读 ``open_browser``。
2. **文案事实**（改动前红）：说明里的关键事实必须与第 1 组逐条对得上，并且不许
   再出现「选 web 就进界面」这类与实现矛盾的承诺。

文案断言一律用 ``in`` 定位事实，不做整句比对——整句比对会把"哪条事实"埋进
一串字里，改一个标点就红，却看不出红的是不是要害。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

import pet.app as app_mod
from pet import harness_launcher as hl
from pet.config import Config

#: 自启目标的全集（与 ``harness_launcher.LAUNCH_TARGETS`` 同源，用例里显式再列一次：
#: 少了哪一项都应该让参数化变红，而不是悄悄少测一格）。
_AUTOSTART_TARGETS = ("auto", "service", "web", "desktop")


@pytest.fixture(autouse=True)
def _no_desktop_boundary(monkeypatch):
    """桌面端安装/运行探测是机器相关的 OS 边界：接上真机时本文件会静默换路径。

    需要桌面端分支的用例在自己的 monkeypatch 里另行覆盖（后 applied 者赢）。
    """
    monkeypatch.setattr(hl, "desktop_install_path", lambda: None)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: False)


def _gate_shell(tmp_path, *, target: str) -> app_mod.AppShell:
    """只带自启链路所需字段的 AppShell 桩（真 Config + 真门方法）。

    门本身就是被测对象，替掉它等于什么都没测：``__new__`` 绕开重型 ``__init__``，
    ``_harness_autostart_wanted`` / ``_dsh_tracker_wanted`` 都是真实现。
    """
    cfg = Config(base=tmp_path)
    cfg.set("harness_autostart", True)
    cfg.set("harness_launch_target", target)
    agent_cfg = dict(cfg.get("agent_link") or {})
    agent_cfg["dsh"] = True
    cfg.set("agent_link", agent_cfg)
    shell = app_mod.AppShell.__new__(app_mod.AppShell)
    shell.config = cfg
    return shell


def _autostart_call_kwargs(tmp_path, monkeypatch, target: str) -> dict:
    """跑一次自启调度，返回 ``launch_harness`` 真正收到的关键字实参。

    线程替身只把 ``start()`` 变成"记下 target 函数"（同 ``test_harness_launcher``
    的先例）：直接执行 ``threading.Thread`` 会把同进程里 DSH 监视器等别的线程
    一起就地跑起来（实测会挂死整套用例）。
    """
    queued: list = []
    calls: list[dict] = []
    monkeypatch.setattr(
        app_mod.threading, "Thread",
        lambda target=None, daemon=None, name=None: SimpleNamespace(
            start=lambda: queued.append(target)),
    )
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda **kw: calls.append(kw) or ("started", "http://127.0.0.1:38080"),
    )
    app_mod.AppShell._maybe_autostart_harness(_gate_shell(tmp_path, target=target))
    assert len(queued) == 1, "三个门都开着时必须调度一次拉起"
    queued[0]()  # 同步跑完自启那一趟（它内部还会重核一遍门）
    assert len(calls) == 1, "自启必须恰好调用一次 launch_harness"
    return calls[0]


# ------------------------------------------------------------------ 行为守卫
@pytest.mark.parametrize("target", _AUTOSTART_TARGETS)
def test_autostart_never_asks_for_a_browser(tmp_path, monkeypatch, target):
    """四个自启目标一律 ``open_browser=False``——issue #352 的口径是"不改行为"。

    这条用例是"文案没骗人"的地基：说明里写着自启只起服务，就靠这里钉住；
    哪天有人为了让 web 目标开页面而改这一行，用例先红，文案与裁定一起重议。
    """
    kwargs = _autostart_call_kwargs(tmp_path, monkeypatch, target)
    assert kwargs["open_browser"] is False
    assert kwargs["target"] == target, "目标值原样透传（desktop 也不许被改写成 web）"


def test_autostart_web_target_really_does_not_open_the_page(monkeypatch):
    """自启 + web 目标：已有实例时直接返回，浏览器一次都不开（issue 的现象）。"""
    opened: list[str] = []
    monkeypatch.setattr(hl.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(hl, "is_running", lambda port=None: True)

    status, url = hl.launch_harness(open_browser=False, target="web")

    assert (status, url) == ("already", "http://127.0.0.1:38080")
    assert opened == [], "自启（open_browser=False）时 web 目标不开页面"


def test_manual_menu_web_target_still_opens_the_page(monkeypatch):
    """手动「启动 dsh web 界面」不受自启口径影响：菜单不传 open_browser（默认 True）。

    两条路的分工要在用例里看得见：自启 `False`、手动「不传」，否则"哪条路会开页面"
    这层区分一旦被抹平，文案又会对不上实现。
    """
    calls: list[dict] = []
    monkeypatch.setattr(
        hl, "launch_harness",
        lambda *a, **kw: calls.append(kw) or ("already", "http://127.0.0.1:38080"),
    )

    hl.launch_harness_gui(SimpleNamespace(show_bubble=lambda *a, **kw: None),
                          action="start", target="web")

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not calls:
        time.sleep(0.01)
    assert calls, "菜单启动在 worker 线程执行：没等到调用说明链路断了"
    assert calls[0]["target"] == "web"
    assert "open_browser" not in calls[0], (
        "手动启动沿用 launch_harness 的默认 open_browser=True（会开页面）；"
        "显式传 False 就把手动这条路也变成了只起服务")


@pytest.mark.parametrize("open_browser", [False, True])
def test_desktop_target_ignores_open_browser(monkeypatch, open_browser):
    """桌面端目标不读 ``open_browser``：自启（False）与手动（True）都拉起桌面端。

    这就是"自启时只有桌面端目标会打开界面"的代码依据；``open_browser`` 只作用于
    web 那条分支。
    """
    exe = Path("D:/dsh-desktop/DeepSeekHarness.exe")
    spawned: list[Path] = []
    monkeypatch.setattr(hl, "DESKTOP_SUPPORTED", True)
    monkeypatch.setattr(hl, "desktop_process_running", lambda: False)
    monkeypatch.setattr(hl, "desktop_install_path", lambda: exe)
    monkeypatch.setattr(hl, "_spawn_desktop", lambda target_exe: spawned.append(target_exe))

    status, info = hl.launch_harness(open_browser=open_browser, target="desktop")

    assert (status, info) == ("started", "desktop")
    assert spawned == [exe], "桌面端分支与 open_browser 无关"


# ------------------------------------------------------------------ 文案事实
def test_desktop_hint_names_the_only_target_that_opens_an_interface():
    """Windows 文案：自启时只有「桌面端界面」会打开界面，web 页面要手动开。"""
    from pet.settings_pet_controls import HARNESS_TARGET_HINT_DESKTOP

    hint = HARNESS_TARGET_HINT_DESKTOP

    # ① 自启时唯一会开界面的目标是桌面端（行为依据：桌面端分支不读 open_browser）。
    assert "只有「桌面端界面」会把界面打开" in hint
    # ② 另外三项在自启时结果相同：只起服务、不开界面（issue 的期望行为表）。
    assert "「自动」「仅 dsh 服务」「dsh web 界面」三项在自启时结果相同" in hint
    assert "不打开界面" in hint
    # ③ 要给用户一条能真的进 web 页面的路，且说明它是手动动作（菜单项原文）。
    assert "启动 dsh web 界面" in hint
    assert "手动打开" in hint
    # ④ 原文案那句承诺必须消失：选 web 并不会让自启打开页面。
    assert "也可以显式选择打开 web 界面" not in hint
    # ⑤ 全局键的作用域句仍在末尾（作用域标注按 endswith 从说明末尾削，见
    #    SettingRow.set_scope_note；挪走半个字都会让标注空挂）。
    assert hint.endswith("此设置影响所有桌宠。")
    # ⑥ 用户文案里不写实现术语（键名 / 参数名 / 命令行开关）。
    for jargon in ("harness_launch_target", "open_browser", "--no-open"):
        assert jargon not in hint


def test_unsupported_hint_does_not_promise_an_interface_at_autostart():
    """非 Windows 文案：桌面端目标置灰 ⇒ 自启一个界面都不会打开，不许再说"选 web 就有"。

    原文案写「想在自启时进界面只能显式选「dsh web 界面」」——与实现正好相反
    （web 目标在自启时也只起服务），是本 issue 最容易被照着做错的一句。
    """
    from pet.settings_pet_controls import HARNESS_TARGET_HINT_UNSUPPORTED

    hint = HARNESS_TARGET_HINT_UNSUPPORTED

    assert "本平台暂不支持自动拉起桌面端（本版本仅 Windows）" in hint
    assert "一个界面都不会打开" in hint
    assert "「自动」「仅 dsh 服务」「dsh web 界面」三项在自启时结果相同" in hint
    assert "不打开界面" in hint
    assert "启动 dsh web 界面" in hint and "手动打开" in hint
    assert "想在自启时进界面只能显式选" not in hint
    assert hint.endswith("此设置影响所有桌宠。")
    for jargon in ("harness_launch_target", "open_browser", "--no-open"):
        assert jargon not in hint
