# -*- coding: utf-8 -*-
"""``app.py`` 服务装配族三处窄耦合的收口守卫（4.5.0 C 线第二刀）。

首拆把服务搬进 ``pet/services/`` 时留了三处**反向读**，登记在
``pet/services/__init__.py`` 的「未解耦清单」：

1. ``VoiceAssembly._chime_wanted`` 逐个点名 festival / divination / todo 三个族的
   speak 判据；
2. ``FestivalAssembly._sync_festival_service`` 末尾直接调 ``_sync_chime_service``；
3. ``VoiceAssembly._ensure_chime_service`` 注入的让位钩子读 ``festival_service``。

本刀把方向翻过来：使用者**自登记**（``CHIME_SPEAK_PREDICATES`` /
``CHIME_YIELD_HOOK``），通道只执行聚合规则（见 ``pet/services/chime_consumers.py``）。

本文件守两件事，且只用真对象：
- **行为**：六条 consumer 到「通道是否存在」的映射、让位结论、以及"节日开关变化
  是否收敛到通道"，全部用真 ``AppShell`` + 真 ``Config`` 断言；
- **所有权**：谁声明、谁不被点名、声明是不是唯一通路（挡住声明 = 行为随之消失，
  证明它不是装饰）。

纪律：这里**不重抄实现**。并集不写成 `or` 表达式复算，而是按"exactly one consumer
on ⇒ 通道需要"这一行为事实逐条断言；次序断言读登记表本身（次序是契约，不是巧合）。
"""
from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from pet.app import AppShell
from pet.config import Config
from pet.festival import festivals_on, normalize_festival_config
from pet.festival import service as festival_service
from pet.services import chime_consumers
from pet.services.divination import DivinationAssembly
from pet.services.festival import FestivalAssembly
from pet.services.todo import TodoAssembly
from pet.services.voice import VoiceAssembly

ROOT = Path(__file__).resolve().parents[1]

#: 拆分前 ``_chime_wanted`` 的 ``or`` 链次序（逐位一致是契约，不是实现细节：
#: 谓词抛异常时的传播次序也属于可观测行为）。
EXPECTED_PREDICATE_OWNERS = (
    FestivalAssembly._festival_speak_wanted,
    VoiceAssembly._self_talk_speak_wanted,
    DivinationAssembly._divination_speak_wanted,
    TodoAssembly._todo_speak_wanted,
    VoiceAssembly._chat_reply_voice_wanted,
)


def _qapp() -> QApplication:
    return QApplication.instance() or QApplication([])


def _bare_shell(config) -> AppShell:
    """裸 AppShell（不构造）：只有 config，方法解析仍走真类（同 gating 族口径）。"""
    shell = object.__new__(AppShell)
    shell.config = config
    return shell


def _stop(shell) -> None:
    """确定性停掉真实定时器，避免用例互相污染。"""
    service = getattr(shell, "voice_chime_service", None)
    if service is not None:
        service.stop()
    festival = getattr(shell, "festival_service", None)
    if festival is not None:
        festival.stop()


# --------------------------------------------------------------- 所有权（谁声明）

def test_voice_assembly_no_longer_names_the_other_assemblies():
    """通道模块的**可执行代码**里不许再出现另外三个族的判据/字段名。

    这是本刀的核心口径：并集可以由通道聚合，但"某族要不要念"这条知识归那一族。
    模块/函数文档字符串里提到名字（说明历史与理由）不算——只扫代码（名称、属性、
    非文档字符串字面量），否则一处注释就能让守卫失效或误红。
    """
    source = (ROOT / "pet" / "services" / "voice.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", ())
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                docstrings.add(id(body[0].value))
    identifiers = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            identifiers.add(node.id)
        elif isinstance(node, ast.Attribute):
            identifiers.add(node.attr)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in docstrings:
                identifiers.add(node.value)

    forbidden = {"_festival_speak_wanted", "_divination_speak_wanted",
                 "_todo_speak_wanted", "festival_service", "divination_service"}
    assert not (forbidden & identifiers), (
        f"语音通道模块又在点名别的族：{sorted(forbidden & identifiers)}；"
        "该族应把判据登记在自己的装配类上（CHIME_SPEAK_PREDICATES）"
    )


def test_registry_module_has_no_imports():
    """登记模块必须零运行期 import：no-chat 打包变体要能单独导入，也不许拖进
    ``pet.chat`` / Qt（``__future__`` 那条不算 import 依赖）。"""
    tree = ast.parse((ROOT / "pet" / "services" / "chime_consumers.py")
                     .read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            offenders.append(ast.unparse(node))
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            offenders.append(ast.unparse(node))
    assert offenders == [], f"chime_consumers.py 出现了运行期 import：{offenders}"


def test_yield_hook_is_owned_by_the_festival_assembly(tmp_path):
    """让位判据住在节日族里；语音族不再持有它。"""
    assert "_chime_should_yield" not in VoiceAssembly.__dict__
    assert FestivalAssembly.__dict__["CHIME_YIELD_HOOK"] == "_chime_should_yield"

    shell = _bare_shell(Config(base=tmp_path))
    hook = chime_consumers.yield_hook(shell)
    assert hook is not None
    assert getattr(hook, "__func__", None) is FestivalAssembly._chime_should_yield, (
        "注入的让位钩子必须解析到节日族的实现，而不是通道自带的常量判据"
    )


def test_speak_predicate_registration_order_matches_the_or_chain(tmp_path):
    """登记次序 = 拆分前 ``or`` 链次序（含通道自己的两条）。"""
    shell = _bare_shell(Config(base=tmp_path))
    owners = tuple(getattr(predicate, "__func__", None)
                   for predicate in chime_consumers.speak_predicates(shell))
    assert owners == EXPECTED_PREDICATE_OWNERS


# ------------------------------------------------------- 行为：并集仍然覆盖六者

@pytest.mark.parametrize("label,keys", [
    ("voice_chime", {"voice_chime_enabled": True}),
    ("festival_speak", {"festival_reminder_enabled": True,
                        "festival_reminder_speak": True}),
    ("divination_speak", {"divination_enabled": True, "divination_speak": True}),
    ("todo_speak", {"todo_reminder_enabled": True, "todo_reminder_speak": True}),
    ("chat_reply", {"chat_reply_voice_enabled": True}),
])
def test_each_consumer_alone_keeps_the_channel_wanted(tmp_path, label, keys):
    """单开任一个 consumer ⇒ 通道需要；全关 ⇒ 不需要（懒创建语义不变）。"""
    cfg = Config(base=tmp_path)
    shell = _bare_shell(cfg)
    assert shell._chime_wanted() is False, f"{label}: 全关时不该白建通道"
    for key, value in keys.items():
        cfg.set(key, value)
    assert shell._chime_wanted() is True, f"{label}: 单开时通道必须存在"


def test_self_talk_alone_keeps_the_channel_wanted(tmp_path):
    """点击自言自语朗读读的是**每宠视图**（``PER_PET_KEYS``），不是主配置。"""
    cfg = Config(base=tmp_path)
    shell = AppShell(_qapp(), cfg, enable_chat=False)
    try:
        assert shell._chime_wanted() is False
        view = shell.instance.config
        view.set("click_show_self_talk", True)
        view.set("self_talk_speak_enabled", True)
        assert shell._chime_wanted() is True
    finally:
        _stop(shell)


def test_declaration_is_the_only_way_a_consumer_reaches_the_union(tmp_path, monkeypatch):
    """挡住某族的登记 ⇒ 它的判据立刻不再参与并集（声明不是装饰，是唯一通路）。"""
    cfg = Config(base=tmp_path)
    cfg.set("divination_enabled", True)
    cfg.set("divination_speak", True)
    shell = _bare_shell(cfg)
    assert shell._chime_wanted() is True
    monkeypatch.setattr(DivinationAssembly, "CHIME_SPEAK_PREDICATES", ())
    assert shell._chime_wanted() is False


# --------------------------------------- 行为：节日开关变化经通道侧收口收敛

#: 冻结「现在」的两个样本：一个平常日、一个命中节日的万圣节（原失败现场）。
#: 两个都跑，是为了让「结论与日历无关」由用例持续看守，而不是一次性核对。
_FROZEN_NOW = (
    datetime(2026, 1, 2, 10, 0),
    datetime(2026, 10, 31, 10, 0),
)


@pytest.fixture(params=_FROZEN_NOW, ids=lambda moment: moment.strftime("%Y-%m-%d"))
def frozen_now(request, monkeypatch):
    """把节日服务看到的「现在」钉死；10:00 有意晚于次数模式的首个提醒点 09:00。

    10:00 不是为了让用例好过，而是为了让「当天真有节日」这种情况也照样被跑到：
    那时 ``start()`` 的启动补提醒（``FestivalReminderService._catch_up``）会当场播报，
    而播报走的是通道的**另一条合法入口** ``ensure_audio_channel()``（为本次调用懒
    创建）。那和本用例要证的「使用者变了只能经 ``_chime_consumers_changed`` 收敛」
    是两件事，混在一起就等于让「今天是几号」决定结论。
    """
    moment = request.param

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    monkeypatch.setattr(festival_service, "datetime", _FrozenDatetime)
    return moment.date()


def test_festival_speak_change_converges_through_the_channel_seam(tmp_path, frozen_now):
    """创建与释放都必须经过 ``_chime_consumers_changed``——没有第二条暗路。

    两段：挡住这条缝 ⇒ 通道不建/不停（证明它是唯一通路）；放行同一动作 ⇒ 当场
    收敛（证明同步语义仍在，没有被改成排队）。

    前提是**与日期无关**的：节日服务「有开关、没内容」——三类节日分类全关，任何
    一天都没有命中，启动补提醒与 30s tick 都无事可做。若不关，撞上节日当天（2026-10-31
    万圣节实测）它会经 ``ensure_audio_channel()`` 直接把通道建出来，第一段断言就随
    日历漂移。关分类不影响本用例的判据：``_festival_speak_wanted`` 只看总开关与
    ``festival_reminder_speak``。
    """
    cfg = Config(base=tmp_path)
    cfg.set("voice_chime_enabled", False)
    cfg.set("festival_reminder_enabled", True)
    cfg.set("festival_reminder_speak", False)
    cfg.set("festival_reminder_cn", False)
    cfg.set("festival_reminder_solar_terms", False)
    cfg.set("festival_reminder_west", False)
    # 前提自检：本配置下「今天」不可能有可播的节日（与日期无关）。有人重新打开
    # 分类开关时这里先红，避免那层日历依赖被悄悄放回来。
    assert festivals_on(frozen_now, normalize_festival_config(cfg)) == ()
    shell = AppShell(_qapp(), cfg, enable_chat=False)
    try:
        assert shell.voice_chime_service is None

        cfg.set("festival_reminder_speak", True)
        shell._chime_consumers_changed = lambda: None
        shell._sync_festival_service()
        assert shell.voice_chime_service is None, (
            "挡住通道侧收口后通道仍被建出来 ⇒ 还有第二处在替通道做决定"
        )

        original = VoiceAssembly._chime_consumers_changed.__get__(shell)
        seen: list[int] = []

        def recording():
            seen.append(1)
            original()

        shell._chime_consumers_changed = recording
        shell._sync_festival_service()
        assert seen == [1], "节日同步必须正好通知通道一次"
        service = shell.voice_chime_service
        assert service is not None and service.is_running() is True

        # 关掉节日语音（报时也没开）⇒ 通道当场释放，同样只经这条缝
        cfg.set("festival_reminder_speak", False)
        shell._sync_festival_service()
        assert seen == [1, 1]
        assert shell.voice_chime_service is None
    finally:
        _stop(shell)


def test_injected_yield_hook_answers_from_live_festival_state(tmp_path):
    """真实壳：钩子是节日的活判据（到期让位、别的不让位），不是恒 False 占位。"""
    cfg = Config(base=tmp_path)
    cfg.set("voice_chime_enabled", True)
    cfg.set("festival_reminder_enabled", True)
    cfg.set("festival_reminder_speak", True)
    cfg.set("festival_reminder_mode", "custom")
    cfg.set("festival_reminder_times", "09:00")
    shell = AppShell(_qapp(), cfg, enable_chat=False)
    try:
        shell._sync_festival_service()
        shell._sync_chime_service()
        service = shell.voice_chime_service
        assert service is not None
        hook = service.yield_slot
        assert callable(hook)
        assert getattr(hook, "__self__", None) is shell
        assert getattr(hook, "__func__", None) is FestivalAssembly._chime_should_yield
        # 2026-02-17 是春节，09:00 是设定点 ⇒ 让位；同一天 10:00 不让位
        assert hook("2026-02-17T09:00#hourly") is True
        assert hook("2026-02-17T10:00#hourly") is False
        # 与壳上同名入口（历史调用面）逐位一致
        assert shell._chime_should_yield("2026-02-17T09:00#hourly") is True
    finally:
        _stop(shell)


def test_yield_hook_is_none_when_nothing_registers_it(tmp_path):
    """没有任何族登记让位钩子时注入 None——那是通道既有的「不让位」语义。"""
    class _NoFestival(VoiceAssembly):
        pass

    shell = object.__new__(_NoFestival)
    assert chime_consumers.yield_hook(shell) is None
