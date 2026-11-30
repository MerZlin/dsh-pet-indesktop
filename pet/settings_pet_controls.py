"""Pet-page control builders for the modern settings dialog (host-based).

ModernSettingsDialog retains a thin delegation method of the same name, so
existing callers and test patches keep working unchanged.
"""

from __future__ import annotations

import json

from PySide6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import autostart as autostart_mod
from . import platform_facts
from . import catalog
from .agent_link import AgentLinkManager
from .music.lyric_controller import (
    LEAD_MAX_SECONDS,
    LEAD_MIN_SECONDS,
    LYRIC_LEAD_SECONDS,
)
from .music.title import FOOBAR_FORMAT_MAX_CHARS
from .config import (
    DEFAULT_CONTEXT_MENU_APPEARANCE,
    DEFAULT_MENU_EASTER_EGG,
    DEFAULT_SELF_TALK_BUBBLE_STYLE,
    DEFAULT_SELF_TALK_DURATION_SECONDS,
    DEFAULT_SELF_TALK_IMAGE_CHANCE,
    DEFAULT_SELF_TALK_MAX_INTERVAL,
    DEFAULT_SELF_TALK_MIN_INTERVAL,
    DEFAULT_SELF_TALK_TEXTS,
    _float_or_default,
)
from .context_menus.icons import vector_widget_icon
from .fun_image_popup import oijingjing_image_path, resolve_fun_asset
from .persona_phrases import PUBLIC_DIALOGUE_EVENTS, phrase_keys
from .persona_template import build_persona_template
from .settings_widgets import (
    AUDIO_NAME_FILTER,
    BrowserDoubleSpinBox,
    BrowserSpinBox,
    ClickSoundPackPicker,
    ColorPicker,
    ModernSelect,
    ResourcePathPicker,
    ResponsiveToggleActionRow,
    SettingRow,
    ToggleSwitch,
    _line_edit,
)
from .speech_bubble import BUBBLE_STYLE_PRESETS


#: 全局键的作用域声明（措辞与设置门禁 2026-10-10 条目同源，规范 §五的原文也是「影响所有桌宠」）。
#:
#: 与 ``ALL_PETS_SCOPE_NOTE`` 分开：那条是**窗口级键**在子宠页的补充说明
#: （"这一行在一窗多宠里作用于整窗"），这条是**全局键**的作用域声明
#: （"改了影响所有桌宠"）。两句话的适用对象不同，不合并成一句。
GLOBAL_SCOPE_NOTE = "（影响所有桌宠）"

#: 「气泡鼠标穿透」（``bubble_click_through``，issue #367）的行说明。
#:
#: 必须讲清三件事，否则用户只会看到"勾了没反应"：① 它解决的是"气泡那块矩形把点击
#: 吃掉了"（气泡本身不做任何事，所以那一下点击等于丢了）；② 默认关 = 今天的行为；
#: ③ 只有 Windows 有实现（``WS_EX_TRANSPARENT``），其它平台记住偏好但不生效。
#: 末尾逐字带 ``GLOBAL_SCOPE_NOTE``：这是**全局键**（窗口级能力只有一份真值）。
BUBBLE_CLICK_THROUGH_HINT = (
    "开启后，气泡所在的那块区域不再挡住鼠标：点在气泡上会直接落到下面的窗口或桌面。"
    "默认关闭；关着的时候气泡那片透明区域仍然会接住点击（气泡自己什么都不做，"
    "这一下点击等于丢了）。只有 Windows 能真正生效，其它系统记住这项设置也不会生效。"
    + GLOBAL_SCOPE_NOTE
)


def self_talk_intervals(host) -> tuple[float, float]:
    """两个自说自话间隔行要写回的值（仍是 `min ≤ max` 归一后的结果）。

    控件按 0.1 s 显示，配置层允许任意浮点。**没被用户动过的那一行写回打开时的原值**：
    这就是"打开设置看一眼再保存"不许改掉 4.4 浮点间隔的那条修复（D4 升级门实测
    33.5 → 34.0）。用户真的动了控件，写的就是他选的值——判据是"控件当前值是否还等于
    打开时控件换算出的值"，不猜别的。
    """
    loaded = getattr(host, "self_talk_intervals_loaded", None) or {}
    values: list[float] = []
    for key, spin in (
        ("self_talk_min_interval", host.min_spin),
        ("self_talk_max_interval", host.max_spin),
    ):
        current = float(spin.value())
        entry = loaded.get(key)
        if entry is not None and current == float(entry.get("shown", current)):
            current = float(entry.get("value", current))
        values.append(current)
    return min(values), max(values)


def write_bubble_click_through(host) -> None:
    """把「气泡鼠标穿透」写回 config（`modern_settings_dialog._write_config` 的一行调用）。

    单独一个函数而不是在对话框里再写一遍键名：`modern_settings_dialog.py` 已无行预算
    余量，而且这个键的控件归属本来就在本模块（`build_pet_controls`）。保存语义与其它
    普通键完全一致（设置窗关闭时的既有写回），不是即时生效的授权键。
    """
    host.config.set("bubble_click_through", host.bubble_click_through_check.isChecked())


#: 「直播捕获兼容」基础文案（描述能力本身）；显式 env legacy（运行期即时切换）
#: 逐字用它。
STREAM_CAPTURE_HINT = "让 OBS 等工具能够枚举并捕获桌宠窗口；OBS 捕获方式请选 Windows 10（1903 及以上），BitBlt 会是黑屏。"
#: 默认（非显式 env legacy）路径的补充说明（T4：重启级切换）。
#:
#: 该键是**拓扑输入**（见 ``overlay_settings_command.is_overlay_topology``）：
#: 勾选后重启走 legacy 单窗 PetWindow 路径，overlay 单合成窗没有可枚举的窗口；
#: 重启时按 T4 口径多只桌宠先收拢为主宠物（活跃宠清单保留，不删档）。
#: 已勾选未重启、以及 overlay 未勾选两种状态共用这句：省略"勾选后"这类前提，
#: 免得用户在已勾选状态下看到「勾选后生效」而以为还要再勾一次。
#:
#: F03：末尾按规范 §五「任意宠可以编辑全局设置，但界面必须说明影响所有桌宠」
#: 补上范围声明——这个键在**每个**身份的设置页上都能编辑（``SlotRoutedConfig``
#: 把它路由进主配置），旧的"子宠页置灰只归主宠页"判据已被推翻。
STREAM_CAPTURE_RESTART_HINT = (
    STREAM_CAPTURE_HINT + "重启后生效；重启时多只桌宠会先收拢为主宠物。"
    + GLOBAL_SCOPE_NOTE
)

#: 子宠设置页对这些键的补充说明（窗口级键：一窗多宠里作用于整窗）。
ALL_PETS_SCOPE_NOTE = "（对所有桌宠生效）"

#: 全局键行里逐字写着的那句范围声明（原本拼在说明末尾）。拆成独立标注时**逐字保留**：
#: 措辞与规范 §五同源，改字就是改语义。
ALL_PETS_SCOPE_SENTENCE = "此设置影响所有桌宠。"

#: 「允许桌宠跨屏」基础文案。全局键、重启级（进程快照）——本行随时可改，但下一次
#: 启动才按新值建窗；关闭态下**屏归属与归属那块屏上的位置**都原样保留（临时承载在
#: 启动那块屏上的几何一个键都不写），所以关掉再开回来，各宠仍回到各自那块屏的
#: 原位置（见 ``overlay_shell._save_child_geometry`` 的分流）。
#:
#: 窗口数按**屏缩放**分流（v4.3.4）：多屏且任一屏 DPR ≠ 1 → 每屏一张合成窗（一张窗
#: 只能有一个 DPR，混合缩放下必有一侧被按错倍率画，issue #307 / #310）；多屏全是
#: 100% → 仍是一张窗铺满整个桌面。所以文案不能写成"永远每屏一张"。
CROSS_SCREEN_HINT = (
    "开启后，桌宠可以被直接拖到任意一块显示器上；默认关闭，重启后生效。"
    "有多块屏且任一块屏的缩放不是 100% 时，每块屏各自有一张合成窗，"
    "桌宠按它所在那块屏的缩放呈现；多块屏的缩放全是 100% 时，仍是一张合成窗铺满整个桌面。"
    "关闭时所有桌宠只留在启动时那块屏，拖不过去；"
    "各宠原来记着的屏与位置不会被清掉，重新开启后仍回到各自那块屏的原位置。"
    + GLOBAL_SCOPE_NOTE
)

#: 混合缩放跨屏（**试验**开关，默认关、重启级）的说明。必须写清三件事：
#: 它只在"多块屏缩放不一致"时有用、它靠窗口的原生坐标换算、算不准就自动收回成
#: 「只留在启动那块屏」。默认关与本机无法验证这两点都要让用户看见（契约 §8/§10）。
#: 跨屏尺寸策略（4.5 小项）的取值 → 文案。取值真源在 ``pet/config.py``；
#: 这里只是**呈现层**的标签表，不复制状态。
CROSS_SCREEN_SIZE_MODE_LABELS = (
    ("keep", "保持大小"),
    ("follow", "跟随缩放"),
)
CROSS_SCREEN_SIZE_MODE_HINT = (
    "跨屏后的大小怎么算。保持大小：跨屏前后看起来一样大（缩放不一致的两块屏之间"
    "会自动换算）；跟随缩放：大小跟着目标屏的缩放走，系统缩放更高的屏上会显得更大。"
    + GLOBAL_SCOPE_NOTE
)

MIXED_CROSS_SCREEN_HINT = (
    "试验功能，默认关闭。多块屏的缩放不一致（例如一块 100%、一块 200%）时，"
    "让桌宠也能被拖到、抛到别的显示器上。它靠窗口的原生坐标换算来实现；"
    "拿不到可信坐标的机器会自动收回成「桌宠只留在启动那块屏」，不会把桌宠放到看不见的地方。"
    "真实双屏混合缩放下是否可见可点尚未验证，请在自己的双屏上实测；重启后生效。"
    + GLOBAL_SCOPE_NOTE
)

#: 作用域标注的接线表：``(行键, 说明末尾那句原文)``——同一句既是"从说明里削掉什么"，
#: 也是"标注显示什么"。行本身照着这张表补标注（见 ``_apply_window_scope_rows``），
#: 因此文案仍然只有说明表一份来源，这里一个字的文案都不新写。
#:
#: - ``stream_capture`` 只 Windows 有行（非 Windows 找不到就跳过）；
#: - ``bubble_click_through`` 三端都有行，但只有 Windows 能真的生效（非 Windows 置灰）；
#: - harness 两行在任何身份下都影响全局（dsh 服务与登录项都只有一份）；
#: - 全部行的说明末尾都逐字带着这句原文（``STREAM_CAPTURE_RESTART_HINT`` /
#:   ``BUBBLE_CLICK_THROUGH_HINT`` / ``HARNESS_TARGET_HINT_*`` / 主文件里「开机自启」
#:   那一行），所以削得掉、不用另抄。
GLOBAL_SCOPE_ROWS: tuple[tuple[str, str], ...] = (
    ("autostart", GLOBAL_SCOPE_NOTE),
    ("stream_capture", GLOBAL_SCOPE_NOTE),
    ("cross_screen", GLOBAL_SCOPE_NOTE),
    ("mixed_cross_screen", GLOBAL_SCOPE_NOTE),
    # 气泡独立鼠标穿透（issue #367）：窗口级能力只有一份真值，说明末尾逐字带这句。
    ("bubble_click_through", GLOBAL_SCOPE_NOTE),
    ("harness_autostart", ALL_PETS_SCOPE_SENTENCE),
    ("harness_launch_target", ALL_PETS_SCOPE_SENTENCE),
)

#: 「省电模式」（idle_low_fps_enabled）文案，按拓扑分流（同 ``stream_capture_hint``）：
#: 两个拓扑现在**都真的降帧**，差别只在落点。
#: - overlay（默认拓扑，2026-10-30 起）：``pet/overlay_idle_fps.py`` 的 governor 在
#:   闲置超阈值后把 clip 的节流除数推成 2，并在每次换动画重新绑的 clip 上复推；
#:   开关同时联动关掉后台动画预热（``app.py`` 建库与 ``_sync_animation_prewarm``）。
#:   接线前该键在 overlay 下只关预热、帧率一帧没降，文案当时据实写过「帧率不受影响」
#:   ——那条旧文案在接线后会变成假话，故同时回正。
#: - legacy：``PetWindow._idle_reduction_active`` + ``_sync_movie_throttle`` 的老路径，
#:   文案逐字未动。
IDLE_LOW_FPS_OVERLAY_HINT = (
    "一段时间不操作桌宠时，动画按半帧率呈现（24fps 素材 → 12fps 效果）"
    "并停止后台动画预热，任何交互立即恢复全帧率（对所有桌宠生效）。"
)
IDLE_LOW_FPS_LEGACY_HINT = (
    "一段时间不操作桌宠时，动画按半帧率呈现（24fps 素材 → 12fps 效果）"
    "并停止后台动画预热，任何交互立即恢复全帧率。"
)

#: 「自启目标」（harness_launch_target）说明文案，按桌面端能力分流（能力口径是
#: ``harness_launcher.DESKTOP_SUPPORTED``，设置页不另写一份平台判定）。
#:
#: **2026-10-26（issue #352）：按自启路径的实际行为回正。** 原两句都写「也可以
#: 显式选择打开 web 界面」，非支持平台那句更写成「想在自启时进界面只能显式选
#: 「dsh web 界面」」——而自启恒传 ``open_browser=False``（``app.py`` 的
#: ``_maybe_autostart_harness``），web 目标在自启时与 service 走同一条"只起服务"
#: 的分支（``harness_launcher.launch_harness``）。所以原句是**兑现不了的承诺**：
#: 用户照它选 web，重启后页面并不会打开（issue 报的就是这个）。
#: 裁定是「如实文案 + 行为一致」，不是改行为去开机弹浏览器——自启时不抢焦点这条
#: 语义保持不变，文案改成说清**哪条路真的会开界面**：
#:
#: - 自启时只有「桌面端界面」会打开界面（桌面端分支不读 ``open_browser``）；
#: - 自动 / 仅 dsh 服务 / dsh web 界面三项在自启时结果相同：只起服务；
#: - 要进 web 页面得手动点右键菜单「启动 dsh web 界面」（那条路不传
#:   ``open_browser``，沿用默认 True）。
#:
#: 两句仍共用首句与末句（作用域句必须在末尾：``SettingRow.set_scope_note`` 按
#: ``endswith`` 从说明末尾削，挪走半个字标注就空挂）。差别在两处：支持平台上
#: 「桌面端界面」可选且会开界面；不支持平台上该项保留但置灰（"暂不可用 ≠ 永久
#: 不支持"），文案给出原因，并且如实承认本平台自启时一个界面都不会打开。
#: 旧版 dsh 不支持后台静默启动时会自行弹浏览器——这条遗留限制两句都要写，
#: 否则"自启不开浏览器"在那种机器上就是假承诺。
HARNESS_TARGET_HINT_DESKTOP = (
    "随桌宠启动时，只有「桌面端界面」会把界面打开（直接启动桌面端应用）。"
    "「自动」「仅 dsh 服务」「dsh web 界面」三项在自启时结果相同："
    "只在后台拉起 dsh 服务，不打开界面（不开浏览器、不弹窗）。"
    "想在自启后进 web 页面，请用右键菜单「启动 dsh web 界面」手动打开。"
    "旧版 dsh 不支持后台静默启动时会自行弹出浏览器页面，桌宠无法阻止。"
    "右键菜单的手动启动不受此设置影响。此设置影响所有桌宠。"
)
HARNESS_TARGET_HINT_UNSUPPORTED = (
    "本平台暂不支持自动拉起桌面端（本版本仅 Windows），「桌面端界面」置灰，"
    "所以自启时一个界面都不会打开。"
    "「自动」「仅 dsh 服务」「dsh web 界面」三项在自启时结果相同："
    "只在后台拉起 dsh 服务，不打开界面（不开浏览器、不弹窗）。"
    "想在自启后进 web 页面，请用右键菜单「启动 dsh web 界面」手动打开。"
    "旧版 dsh 不支持后台静默启动时会自行弹出浏览器页面，桌宠无法阻止。"
    "右键菜单的手动启动不受此设置影响。此设置影响所有桌宠。"
)

#: overlay 单合成窗下物理上只能整窗生效的窗口级键（一窗多宠）：一套窗旗标
#: （置顶 / 鼠标穿透 / 光标隐藏穿透 / 全屏隐藏）、一个窗口透明度、一份锁位与
#: 拖拽修饰钳制。
OVERLAY_WINDOW_SCOPE_IDS = (
    "on_top",
    "mouse_through",
    "pet_opacity",
    "lock_position",
    "shift_drag",
    "cursor_hidden_passthrough",
    "auto_hide_fullscreen",
)


def _is_overlay_topology() -> bool:
    """拓扑判定（懒 import：设置进程禁止导入重量级模块，见模块 docstring）。"""
    from . import overlay_settings_command

    return overlay_settings_command.is_overlay_topology()


def stream_capture_hint() -> str:
    """「直播捕获兼容」说明文案（T4 / PHASE4_DESIGN.md:80-82）。

    文案按**当前进程的拓扑输入**分流：

    - 显式 ``PET_RENDER_TOPOLOGY=legacy``（dev 逃生门）：本进程就是 legacy，
      PetWindow 运行期即时生效（``window_screen.py`` 的
      set_stream_capture_mode），逐字原提示、不提示重启；
    - 其余（默认 overlay，或已勾选捕获模式 = 重启后走 legacy）：该键是**重启级
      切换**——勾选只落配置，本进程不会翻拓扑，故如实说明重启与多宠收拢。

    文案落在本模块（控件本体也在这里）而不是 ``modern_settings_dialog``：
    后者的行数预算只随实测校准，能不加行就不加。
    """
    from . import overlay_settings_command

    if overlay_settings_command.env_forces_legacy():
        return STREAM_CAPTURE_HINT
    return STREAM_CAPTURE_RESTART_HINT


def idle_low_fps_hint() -> str:
    """「省电模式」说明文案（按渲染拓扑分流，同 ``stream_capture_hint``）。"""
    if _is_overlay_topology():
        return IDLE_LOW_FPS_OVERLAY_HINT
    return IDLE_LOW_FPS_LEGACY_HINT


def harness_target_hint(desktop_available: bool) -> str:
    """「自启目标」说明文案（按桌面端能力分流）。

    ``desktop_available`` 由调用方从 ``harness_launcher.DESKTOP_SUPPORTED`` 读入
    （该常量是桌面端能力的唯一平台口径，设置页不另写一份判定）：本函数只做文案
    选择，不自己探平台，两个分支都能脱离真实平台直接测。

    文案落在本模块（与 ``stream_capture_hint`` 同一先例）而不是
    ``modern_settings_dialog``：后者的行数预算只随实测校准，能不加行就不加。
    """
    if desktop_available:
        return HARNESS_TARGET_HINT_DESKTOP
    return HARNESS_TARGET_HINT_UNSUPPORTED


def _apply_window_scope_rows(host) -> None:
    """overlay 一窗多宠：slot 页给窗口级键补「对所有桌宠生效」。

    slot 页写的是自己的 ``config-slot-N.json``，但这些键在单合成窗里作用于整窗
    ——不提示的话用户会以为改的只是那一只。每个 slot 页都加（#271 起主宠页也是
    slot0 页，同口径标注），legacy 不加（每宠独立窗口，键确实只作用于自己）。

    行分散在多个模块构建（互动域的「鼠标穿透」在 ``settings_interaction``），
    故在所有行就位后按 objectName 统一补，与 ``_apply_dialogue_scope_rows`` 同
    一形态；行尚未构建时静默跳过。标注走 ``SettingRow.set_scope_note``：挂在标签那一行的
    右边（不再粘在灰说明末尾，也不独占一行），``accessibleDescription`` 仍是"说明 + 标注"全文。

    同时把**全局键**（``GLOBAL_SCOPE_ROWS``）的同类声明一并拆出来——两者都是
    "改了谁受影响"，同一处置、同一处调用，故合成一个 pass（主文件的行数预算不
    允许再接线一次）。
    """
    for setting_id, note in GLOBAL_SCOPE_ROWS:
        row = host.findChild(SettingRow, f"settingRow_{setting_id}")
        if row is None:
            continue
        if row.scope_note.text() != note:
            row.set_scope_note(note)
    if not getattr(getattr(host, "config", None), "instance_id", None):
        return
    if not _is_overlay_topology():
        return
    for setting_id in OVERLAY_WINDOW_SCOPE_IDS:
        row = host.findChild(SettingRow, f"settingRow_{setting_id}")
        if row is None or row.scope_note.text() == ALL_PETS_SCOPE_NOTE:
            continue
        row.set_scope_note(ALL_PETS_SCOPE_NOTE)


def build_pet_controls(host) -> None:
    from .modern_settings_dialog import dialogue_params_hint
    host.scale_combo = ModernSelect(host, width=132)
    current_scale = float(host.config.get("scale", catalog.DEFAULT_SCALE))
    scales = list(catalog.SCALE_STEPS)
    if not any(abs(current_scale - value) < 0.001 for value in scales):
        scales.append(current_scale)
        scales.sort()
    for scale in scales:
        host.scale_combo.addItem(f"{int(round(catalog.CANVAS_W * scale))} px", scale)
    host.scale_combo.setCurrentIndex(host.scale_combo.findData(current_scale))

    # 生小肥鱼尺寸策略：默认继承主肥鱼大小；关闭后使用 spawn_scale 独立选择。
    host.spawn_inherit_size_check = ToggleSwitch(host)
    host.spawn_inherit_size_check.setChecked(bool(host.config.get("spawn_inherit_size", True)))
    host.spawn_scale_combo = ModernSelect(host, width=132)
    current_spawn_scale = float(host.config.get("spawn_scale", catalog.DEFAULT_SCALE))
    spawn_scales = list(catalog.SCALE_STEPS)
    if not any(abs(current_spawn_scale - value) < 0.001 for value in spawn_scales):
        spawn_scales.append(current_spawn_scale)
        spawn_scales.sort()
    for scale in spawn_scales:
        host.spawn_scale_combo.addItem(f"{int(round(catalog.CANVAS_W * scale))} px", scale)
    host.spawn_scale_combo.setCurrentIndex(host.spawn_scale_combo.findData(current_spawn_scale))
    host.clear_spawned_pets_btn = QPushButton("一键退出…", host)
    host.clear_spawned_pets_btn.clicked.connect(host._on_clear_spawned_pets)
    from .settings_slot_config import is_main_identity

    if not is_main_identity(host.config.instance_id):
        # 这个动作是**全局**的「退出全部子肥鱼」：只有主身份页能发（子宠页里没有
        # "子肥鱼"这个对象可管）。判据必须是"主身份"而不是"身份非空"——slot0 从
        # G1 起有显式 `slot-0` 身份，按非空判会把**主宠自己的页面**也置灰，而
        # tooltip 让用户"去主肥鱼设置"，用户就在那儿。子宠页的提示必须指向真实
        # 可达的入口（托盘/右键菜单里有同一条动作），不能指向不存在的地方。
        host.clear_spawned_pets_btn.setEnabled(False)
        host.clear_spawned_pets_btn.setToolTip("这是全局操作：请在主肥鱼的设置或托盘菜单里操作")

    host.on_top_check = ToggleSwitch(host)
    host.on_top_check.setChecked(bool(host.config.get("on_top", True)))
    # 允许桌宠跨屏（全局键、重启级）：唯一消费者是 overlay 壳的宿主化路径
    # （overlay_shell 的屏宿主分配/跨屏路由）。legacy 单窗 PetWindow 自己就是一个
    # 真窗口，本来就能跨显示器拖动，本开关对它没有第二个读点 ⇒ 非 overlay 拓扑下
    # 如实置灰 + 说明，不留"改了没反应"的活开关。
    host.cross_screen_check = ToggleSwitch(host)
    host.cross_screen_check.setChecked(bool(host.config.get("allow_cross_screen", False)))
    if not _is_overlay_topology():
        host.cross_screen_check.setEnabled(False)
        host.cross_screen_check.setToolTip("仅单合成窗（overlay）拓扑生效")
    # 混合缩放跨屏（**试验**、默认关、重启级）：多块屏缩放不一致时也允许宠离开
    # 自己那块屏。默认关 = 与今天逐位相同；本机没有混合缩放的物理双屏，真实可见/
    # 可点无法验证，所以它是显式试验开关而不是默认行为（契约见
    # docs/MIXED-DPI-CROSS-SCREEN-CONTRACT-2026-10-26.md）。
    host.mixed_cross_screen_check = ToggleSwitch(host)
    host.mixed_cross_screen_check.setChecked(
        bool(host.config.get("allow_cross_screen_mixed_dpr", False)))
    if not _is_overlay_topology():
        host.mixed_cross_screen_check.setEnabled(False)
        host.mixed_cross_screen_check.setToolTip("仅单合成窗（overlay）拓扑生效")
    # 跨屏尺寸策略（4.5 小项）：**父开关的二级选择**，只在「允许桌宠跨屏」打开时
    # 出现（关掉时整行隐藏，见 modern_settings_dialog 的行装配）。控件复用既有的
    # `ModernSelect`（带弹出菜单的自绘选择器）而不是再放一个 ToggleSwitch：这里
    # 是「二选一」而非「开/关」，本仓没有分段控件原语、`QPushButton:checked` 也
    # 没有 QSS 面（自造一个就是新皮肤），按 desktop-pet-ui-style 的"复用最近组件"
    # 取这个选择器。持久化 owner 只有主配置 `cross_screen_size_mode`。
    host.cross_screen_size_mode_select = ModernSelect(host, width=132)
    for _value, _label in CROSS_SCREEN_SIZE_MODE_LABELS:
        host.cross_screen_size_mode_select.addItem(_label, _value)
    _size_mode = str(host.config.get("cross_screen_size_mode", "keep") or "keep")
    _size_index = next(
        (i for i, (value, _label) in enumerate(CROSS_SCREEN_SIZE_MODE_LABELS)
         if value == _size_mode), 0)
    host.cross_screen_size_mode_select.setCurrentIndex(_size_index)
    if not _is_overlay_topology():
        host.cross_screen_size_mode_select.setEnabled(False)
        host.cross_screen_size_mode_select.setToolTip("仅单合成窗（overlay）拓扑生效")
    host.no_move_check = ToggleSwitch(host)
    host.no_move_check.setChecked(bool(host.config.get("no_move", False)))
    host.mouse_through_check = ToggleSwitch(host)
    host.mouse_through_check.setChecked(bool(host.config.get("mouse_through", False)))
    # 气泡独立鼠标穿透（issue #367）：**控件恒创建**——`SettingRow` 不接受 None 控件，
    # 非 Windows 上置灰 + tooltip 说明原因（能力不存在就说清楚，不藏起来）。
    host.bubble_click_through_check = ToggleSwitch(host)
    host.bubble_click_through_check.setChecked(bool(host.config.get("bubble_click_through", False)))
    if not platform_facts.is_windows():
        host.bubble_click_through_check.setEnabled(False)
        host.bubble_click_through_check.setToolTip(
            "只有 Windows 能真正让点击穿过气泡；本平台这一项不生效")
    # Windows 专属的光标隐藏穿透仅在 Windows 创建，避免非 Windows 未入布局时游离到窗口左上角。
    host.cursor_hidden_passthrough_check = None
    if platform_facts.is_windows():
        host.cursor_hidden_passthrough_check = ToggleSwitch(host)
        host.cursor_hidden_passthrough_check.setChecked(bool(host.config.get("cursor_hidden_passthrough", True)))
    host.drag_physics_check = ToggleSwitch(host)
    host.drag_physics_check.setChecked(bool(host.config.get("drag_physics", False)))
    # 静止放手下落（#219）：低速松手零初速受重力落地。独立于「拖动物理」——
    # 拖动物理关时低速松手同样是「原地放下」，用户要的下落不该被那个开关挡住。
    host.drop_gravity_check = ToggleSwitch(host)
    host.drop_gravity_check.setChecked(bool(host.config.get("drop_gravity", False)))
    if not _is_overlay_topology():
        # 静止放手下落只被 sprite 路径消费（pet_sprite；legacy 的 PetWindow 没有
        # 对应行为）。捕获模式接通后 legacy 已是真实用户路径，开关摆在那里改了
        # 没反应 ⇒ 如实置灰 + 说明（同节其它行 legacy 真的消费，保持可用）。
        host.drop_gravity_check.setEnabled(False)
        host.drop_gravity_check.setToolTip("仅单合成窗（overlay）拓扑生效")
    # 「单进程多开」开关不再创建（拓扑收口 Phase A：设置页隐藏；
    # 游离 ToggleSwitch 会被孤儿开关测试拦截）。

    # 甩出力度四档：gentle (轻柔) / standard (标准) / strong (强力) / crazy (疯狂)
    host.throw_strength_select = ModernSelect(host, width=132)
    host.throw_strength_select.addItem("轻柔", "gentle")
    host.throw_strength_select.addItem("标准", "standard")
    host.throw_strength_select.addItem("强力", "strong")
    host.throw_strength_select.addItem("疯狂", "crazy")
    current_strength = str(host.config.get("throw_strength", "standard") or "standard")
    host.throw_strength_select.setCurrentData(current_strength if current_strength in {"gentle", "standard", "strong", "crazy"} else "standard")

    # 弹弓弹射开关
    host.slingshot_check = ToggleSwitch(host)
    host.slingshot_check.setChecked(bool(host.config.get("slingshot_enabled", True)))

    # 多开碰撞设置
    host.collision_enabled_check = ToggleSwitch(host)
    host.collision_enabled_check.setChecked(bool(host.config.get("collision_enabled", True)))
    host.collision_restitution_spin = BrowserDoubleSpinBox(host)
    host.collision_restitution_spin.setRange(0.0, 1.0)
    host.collision_restitution_spin.setSingleStep(0.05)
    host.collision_restitution_spin.setDecimals(2)
    host.collision_restitution_spin.setValue(float(_float_or_default(host.config.get("collision_restitution", 0.82), 0.82, 0.0, 1.0)))
    host.collision_friction_spin = BrowserDoubleSpinBox(host)
    host.collision_friction_spin.setRange(0.0, 0.30)
    host.collision_friction_spin.setSingleStep(0.01)
    host.collision_friction_spin.setDecimals(2)
    host.collision_friction_spin.setValue(float(_float_or_default(host.config.get("collision_friction", 0.08), 0.08, 0.0, 0.30)))
    host.collision_mass_scale_spin = BrowserDoubleSpinBox(host)
    host.collision_mass_scale_spin.setRange(0.5, 2.0)
    host.collision_mass_scale_spin.setSingleStep(0.1)
    host.collision_mass_scale_spin.setDecimals(2)
    host.collision_mass_scale_spin.setValue(float(_float_or_default(host.config.get("collision_mass_scale", 1.0), 1.0, 0.5, 2.0)))
    host.collision_impulse_cap_spin = BrowserDoubleSpinBox(host)
    host.collision_impulse_cap_spin.setRange(1000.0, 12000.0)
    host.collision_impulse_cap_spin.setSingleStep(500.0)
    host.collision_impulse_cap_spin.setDecimals(0)
    host.collision_impulse_cap_spin.setValue(float(_float_or_default(host.config.get("collision_impulse_cap", 9000.0), 9000.0, 1000.0, 12000.0)))
    host.collision_sound_check = ToggleSwitch(host)
    host.collision_sound_check.setChecked(bool(host.config.get("collision_sound_enabled", True)))
    host.collision_sound_volume_spin = BrowserSpinBox(host)
    host.collision_sound_volume_spin.setRange(0, 100)
    host.collision_sound_volume_spin.setSuffix(" %")
    collision_sound_vol = float(host.config.get("collision_sound_volume", 0.70))
    host.collision_sound_volume_spin.setValue(int(round(collision_sound_vol * 100)))

    host.lock_position_check = ToggleSwitch(host)
    host.lock_position_check.setChecked(bool(host.config.get("lock_position", False)))
    host.shift_drag_check = ToggleSwitch(host)
    host.shift_drag_check.setChecked(bool(host.config.get("shift_drag", False)))
    host.pet_opacity_spin = BrowserSpinBox(host)
    host.pet_opacity_spin.setRange(10, 100)
    host.pet_opacity_spin.setSuffix(" %")
    host.pet_opacity_spin.setValue(int(_float_or_default(host.config.get("pet_opacity", 100), 100, 10, 100)))
    host.autostart_check = ToggleSwitch(host)
    host._autostart_initial = autostart_mod.is_enabled()
    host.autostart_check.setChecked(host._autostart_initial)
    # 开机自启是**全局**键（`autostart_wanted` 写在主配置，系统登录项只有一份），
    # 但**任意宠**都能改它——界面必须自己说清影响范围，而不是把自己置灰。旧判据
    # `if instance_id` 在 slot0 拿到显式身份后把主宠页也一起禁掉了，tooltip 却让人
    # "去主桌宠设置"，指向一个用户正站着的地方（2026-10-10 终审 A04-b）。
    host.autostart_check.setToolTip("影响所有桌宠：系统登录项只有一份。")
    host.dock_icon_check = None
    if platform_facts.is_macos():
        host.dock_icon_check = ToggleSwitch(host)
        host.dock_icon_check.setChecked(bool(host.config.get("show_dock_icon", True)))

    # 点击音效控件群
    host.click_sound_check = ToggleSwitch(host)
    host.click_sound_check.setChecked(bool(host.config.get("click_sound_enabled", True)))
    host.click_sound_picker = ClickSoundPackPicker(
        host.config.get("click_sound_pack"),
        parent=host,
    )
    host.click_sound_volume_spin = BrowserSpinBox(host)
    host.click_sound_volume_spin.setRange(0, 100)
    host.click_sound_volume_spin.setSuffix(" %")
    click_vol = float(host.config.get("click_sound_volume", 0.70))
    host.click_sound_volume_spin.setValue(int(round(click_vol * 100)))

    host.click_sound_preview_btn = QPushButton("试听", host)
    host.click_sound_preview_btn.setIcon(vector_widget_icon(host.click_sound_preview_btn, "sound", 14))
    host.click_sound_preview_btn.setFixedWidth(72)
    host.click_sound_preview_btn.clicked.connect(host._preview_click_sound)

    # 动作专属音效（issue #344）：**全局**两键（素材随角色包走，不按宠存音量）。
    # 没有素材时打开它也没有声音——空态在「角色与素材」页如实写着。
    # 两个拓扑都接线（4.5.0 收口 D 表 #344a）：overlay 的起播缝是 sprite 的
    # ``bind_clip``，legacy 单窗（含直播捕获）是 ``PetWindow._switch``，两侧走同一个
    # ``action_sound_wiring`` 与同一份 ``decide``，故这里**不按拓扑置灰**。
    host.action_sound_check = ToggleSwitch(host)
    host.action_sound_check.setChecked(bool(host.config.get("action_sound_enabled", False)))
    host.action_sound_volume_spin = BrowserSpinBox(host)
    host.action_sound_volume_spin.setRange(0, 100)
    host.action_sound_volume_spin.setSuffix(" %")
    host.action_sound_volume_spin.setValue(
        int(round(float(host.config.get("action_sound_volume", 0.70)) * 100)))
    # 音效包导入 + 逐段试听（issue #344b）：整块住在 domain 模块里（本文件与
    # 骨架文件都不留职责；``modern_settings_dialog`` 的余量是 0）。
    from .settings_domains.sound_pack import build_sound_pack_panel

    host.action_sound_pack_panel = build_sound_pack_panel(host, data_dir=host.config.dir)

    host.click_sound_check.toggled.connect(host._update_click_sound_controls)
    # 音效开关即时生效：对话框的批量写回发生在关闭时，但声音开关是即时
    # 听觉反馈——用户关掉后期望立刻静音，而不是等关对话框。
    host.click_sound_check.toggled.connect(host._apply_click_sound_enabled_now)
    host.click_balance_check = None
    if host.include_ai:
        host.click_balance_check = ToggleSwitch(host)
        host.click_balance_check.setChecked(bool(host.config.get("click_show_balance", False)))
    host.click_self_talk_check = ToggleSwitch(host)
    host.click_self_talk_check.setChecked(bool(host.config.get("click_show_self_talk", False)))
    host.click_self_talk_speak_check = ToggleSwitch(host)
    host.click_self_talk_speak_check.setChecked(bool(host.config.get("self_talk_speak_enabled", False)))
    # 周期气泡同句朗读（issue #347 的运行时 + 4.5.0 收口）。**每宠**键，且与点击朗读
    # 分成两行：周期气泡 20–60 秒一拍，跟着点击朗读一起开等于替用户多加一种打扰。
    # 行在「互动 · 自言自语」标签（settings_interaction.build_self_talk_rows），
    # voice 模块未激活时不挂出（与点击朗读行同一条既有规则）。
    host.self_talk_periodic_speak_check = ToggleSwitch(host)
    host.self_talk_periodic_speak_check.setChecked(
        bool(host.config.get("self_talk_periodic_speak", False))
    )
    host.self_talk_voice_precache_check = ToggleSwitch(host)
    host.self_talk_voice_precache_check.setChecked(
        bool(host.config.get("self_talk_voice_precache_enabled", False))
    )
    host.music_sing_check = ToggleSwitch(host)
    host.music_sing_check.setChecked(bool(host.config.get("music_sing_enabled", False)))
    host.music_lyric_check = ToggleSwitch(host)
    host.music_lyric_check.setChecked(bool(host.config.get("music_lyric_enabled", False)))
    # 浏览器媒体会话开关只在 Windows 创建：SMTC 是 Windows 专属能力，非 Windows
    # 建了也没效果（违反 settings 门禁「永久不支持的能力不创建控件」）。与
    # cursor_hidden_passthrough_check 同一处置——控件与设置行一起条件创建。
    host.music_browser_media_check = None
    if platform_facts.is_windows():
        host.music_browser_media_check = ToggleSwitch(host)
        host.music_browser_media_check.setChecked(
            bool(host.config.get("music_browser_media_enabled", False))
        )
    # foobar2000 歌词（#228）同样只在 Windows 建控件：窗口标题源走 Win32 枚举，
    # 其它平台建了也没效果。格式串输入框是**高级**项——自动模式已经能工作，只有
    # 用户在 foobar 里改过「窗口标题」时才需要它把歌名/歌手切准。
    host.foobar_lyrics_check = None
    host.foobar_title_format_edit = None
    if platform_facts.is_windows():
        host.foobar_lyrics_check = ToggleSwitch(host)
        host.foobar_lyrics_check.setChecked(
            bool(host.config.get("foobar_lyrics_enabled", False))
        )
        host.foobar_title_format_edit = _line_edit(
            str(host.config.get("foobar_title_format", "") or "")
        )
        host.foobar_title_format_edit.setMaxLength(FOOBAR_FORMAT_MAX_CHARS)
        host.foobar_title_format_edit.setPlaceholderText("留空 = 自动")
    host.agent_cost_check = ToggleSwitch(host)
    host.agent_cost_check.setChecked(bool(host.config.get("agent_cost_enabled", False)))
    host.music_lyric_lead_spin = BrowserDoubleSpinBox(host)
    host.music_lyric_lead_spin.setRange(LEAD_MIN_SECONDS, LEAD_MAX_SECONDS)
    host.music_lyric_lead_spin.setSingleStep(0.1)
    host.music_lyric_lead_spin.setDecimals(1)
    host.music_lyric_lead_spin.setSuffix(" 秒")
    host.music_lyric_lead_spin.setValue(
        float(host.config.get("music_lyric_lead_seconds", LYRIC_LEAD_SECONDS))
    )
    host.golden_spin_click_check = ToggleSwitch(host)
    host.golden_spin_click_check.setChecked(bool(host.config.get("golden_spin_on_click", False)))
    host.golden_spin_direct_check = ToggleSwitch(host)
    host.golden_spin_direct_check.setChecked(bool(host.config.get("golden_spin_direct", False)))
    host.edge_probe_check = ToggleSwitch(host)
    host.edge_probe_check.setChecked(bool(host.config.get("edge_probe_enabled", False)))
    host.balance_refresh_spin = None
    host.balance_tier_mode_select = None
    host.balance_tier_peak_edit = None
    host.balance_tier_idle_edit = None
    host.balance_tier_color_check = None
    if host.include_ai:
        host.balance_refresh_spin = BrowserSpinBox(host)
        host.balance_refresh_spin.setRange(0, 1440)
        host.balance_refresh_spin.setSuffix(" 分钟")
        host.balance_refresh_spin.setValue(int(host.config.get("balance_refresh_minutes", 0) or 0))
        host.balance_tier_mode_select = ModernSelect(host, width=180)
        host.balance_tier_mode_select.addItem("空闲 / 高峰（默认）", "default")
        host.balance_tier_mode_select.addItem("梁文谷 / 梁文峰", "liangwen")
        host.balance_tier_mode_select.addItem("自定义", "custom")
        host.balance_tier_mode_select.setCurrentData(
            str(host.config.get("balance_tier_labels_mode", "default") or "default")
        )
        host.balance_tier_peak_edit = QLineEdit(host)
        host.balance_tier_peak_edit.setPlaceholderText("高峰文本，例如：梁文峰")
        host.balance_tier_peak_edit.setText(str(host.config.get("balance_tier_label_peak", "") or ""))
        host.balance_tier_idle_edit = QLineEdit(host)
        host.balance_tier_idle_edit.setPlaceholderText("空闲文本，例如：梁文谷")
        host.balance_tier_idle_edit.setText(str(host.config.get("balance_tier_label_idle", "") or ""))
        host.balance_tier_color_check = ToggleSwitch(host)
        host.balance_tier_color_check.setChecked(bool(host.config.get("balance_tier_color_enabled", True)))
    host.auto_hide_fullscreen_check = None
    host.stream_capture_check = None
    if platform_facts.is_windows():
        host.auto_hide_fullscreen_check = ToggleSwitch(host)
        host.auto_hide_fullscreen_check.setChecked(bool(host.config.get("auto_hide_fullscreen", True)))
        host.stream_capture_check = ToggleSwitch(host)
        host.stream_capture_check.setChecked(bool(host.config.get("stream_capture_mode", False)))
        # F03（2026-10-10 终审）：这里**不**按身份置灰。旧实现的理由是"子宠页保存只写
        # config-slot-N.json、拓扑判定只读主配置 ⇒ 点什么都不生效"，但这条理由已被
        # ``SlotRoutedConfig`` 的全局路由推翻：非每宠键一律落主 config.json，
        # 而正常 UI 入口**只有** slot 身份（``--instance slot-0`` / ``slot-N``），
        # 按"身份非空"判会把 slot0 自己的页面也拒掉，连已开捕获模式的用户都关不掉它。
        # 规范 §五：任意宠可以编辑全局设置，界面说清"影响所有桌宠"即可（文案在
        # ``stream_capture_hint``）。

    host.speed_select = ModernSelect(host, width=112)
    current_speed = float(host.config.get("playback_speed", 1.0))
    speeds = [0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0, 4.0]
    if not any(abs(current_speed - value) < 0.001 for value in speeds):
        speeds.append(current_speed)
        speeds.sort()
    for speed in speeds:
        host.speed_select.addItem(f"{speed:g}x", speed)
    host.speed_select.setCurrentData(current_speed)
    host.gap_spin = BrowserDoubleSpinBox(host)
    host.gap_spin.setRange(0.0, 3600.0)
    host.gap_spin.setSingleStep(0.5)
    host.gap_spin.setDecimals(1)
    host.gap_spin.setSuffix(" 秒")
    host.gap_spin.setValue(float(host.config.get("animation_gap_seconds", 0.0)))

    host.self_talk_check = ToggleSwitch(host)
    host.self_talk_check.setChecked(bool(host.config.get("self_talk_enabled", False)))
    host.idle_low_fps_check = ToggleSwitch(host)
    host.idle_low_fps_check.setChecked(bool(host.config.get("idle_low_fps_enabled", False)))
    host.self_talk_duration_spin = BrowserDoubleSpinBox(host)
    host.self_talk_duration_spin.setRange(1.0, 300.0)
    host.self_talk_duration_spin.setSingleStep(0.5)
    host.self_talk_duration_spin.setDecimals(1)
    host.self_talk_duration_spin.setSuffix(" 秒")
    host.self_talk_duration_spin.setValue(float(host.config.get(
        "self_talk_duration_seconds", DEFAULT_SELF_TALK_DURATION_SECONDS
    )))
    host.bubble_style_select = ModernSelect(host, width=172)
    for value, preset in BUBBLE_STYLE_PRESETS.items():
        host.bubble_style_select.addItem(str(preset["label"]), value)
    host.bubble_style_select.setCurrentData(
        str(host.config.get("self_talk_bubble_style", DEFAULT_SELF_TALK_BUBBLE_STYLE))
    )
    host.min_spin = BrowserDoubleSpinBox(host)
    host.max_spin = BrowserDoubleSpinBox(host)
    host.self_talk_intervals_loaded = {}
    for key, spin, value in (
        ("self_talk_min_interval", host.min_spin,
         host.config.get("self_talk_min_interval", DEFAULT_SELF_TALK_MIN_INTERVAL)),
        ("self_talk_max_interval", host.max_spin,
         host.config.get("self_talk_max_interval", DEFAULT_SELF_TALK_MAX_INTERVAL)),
    ):
        spin.setRange(5.0, 3600.0)
        # 0.1 s：与 `animation_gap_seconds` / `self_talk_duration_seconds` 那几行同精度。
        # 0 位小数会把 4.4 写下的浮点间隔当场四舍五入（33.5 → 34），而配置层允许任意
        # 浮点（`config._float_or_default`，5.0–3600.0）——D4 升级门实测值就是这么丢的。
        spin.setDecimals(1)
        spin.trim_whole_decimals = True   # 默认 20/60 秒仍显示 "20 秒"，不是 "20.0 秒"
        spin.setSuffix(" 秒")
        spin.setValue(float(value))
        # 打开时的原值 + 控件换算后的显示值。保存时"这一行没被动过"就写回原值，
        # 于是超过 0.1 s 的历史精度（33.25）也不会被控件吃掉。
        host.self_talk_intervals_loaded[key] = {
            "value": float(value), "shown": float(spin.value()),
        }
    host.texts_edit = QPlainTextEdit(host)
    host.texts_edit.setMinimumSize(240, 82)
    host.texts_edit.setMaximumHeight(170)
    texts = host.config.get("self_talk_texts", DEFAULT_SELF_TALK_TEXTS)
    host.texts_edit.setPlainText("\n".join(str(item) for item in texts))
    host.self_talk_image_dir_picker = ResourcePathPicker(
        str(host.config.get("self_talk_image_dir", "") or ""),
        directory=True,
        image_preview=True,
        parent=host,
    )
    host.self_talk_image_scale_spin = BrowserSpinBox(host)
    host.self_talk_image_scale_spin.setRange(50, 300)
    host.self_talk_image_scale_spin.setSuffix(" %")
    host.self_talk_image_scale_spin.setValue(int(host.config.get("self_talk_image_scale", 100)))
    host.self_talk_image_chance_spin = BrowserSpinBox(host)
    host.self_talk_image_chance_spin.setRange(0, 100)
    host.self_talk_image_chance_spin.setSuffix(" %")
    host.self_talk_image_chance_spin.setValue(
        int(host.config.get("self_talk_image_chance", DEFAULT_SELF_TALK_IMAGE_CHANCE))
    )
    # 气泡文字大小：与配图大小并列的独立系数（气泡与字号一起等比放大）
    host.bubble_text_scale_spin = BrowserSpinBox(host)
    host.bubble_text_scale_spin.setRange(50, 300)
    host.bubble_text_scale_spin.setSuffix(" %")
    host.bubble_text_scale_spin.setValue(int(host.config.get("bubble_text_scale", 100)))
    host.click_talk_bindings_btn = QPushButton("编辑…", host)
    host.click_talk_bindings_btn.setObjectName("clickTalkBindingsButton")
    host.click_talk_bindings_btn.clicked.connect(host._open_click_talk_bindings)

    # Agent 联动：agent_link 配置（思考文案编辑已移除；后续音效/专属层共用此引用）
    agent_link_cfg = host.config.get("agent_link", {})

    host.dialogue_mode_select = ModernSelect(host, width=190)
    for label, value in (("默认模式", "legacy"), ("鲸鱼娘女仆模式", "whale_maid"), ("自定义台词", "custom")):
        host.dialogue_mode_select.addItem(label, value)
    host.dialogue_mode_select.setCurrentData(str(host.config.get("dialogue_mode", "legacy") or "legacy"))
    # 统一预设：global 层是编辑区默认面（flat 旧结构 = global；双层取 global）
    configured_phrases = host.config.get("dialogue_phrases", {})
    if isinstance(configured_phrases, dict) and ("global" in configured_phrases or "agents" in configured_phrases):
        preset_global = configured_phrases.get("global")
        if not isinstance(preset_global, dict):
            preset_global = {}
        preset_agents = configured_phrases.get("agents")
        if not isinstance(preset_agents, dict):
            preset_agents = {}
    else:
        preset_global = configured_phrases if isinstance(configured_phrases, dict) else {}
        preset_agents = {}

    # 逐 Agent 覆盖层（delta）编辑缓冲：scope（""=global / agent_key）→ {事件: 文本}
    host.dialogue_scope_select = ModernSelect(host, width=190)
    host.dialogue_scope_select.addItem("默认（全局文案）", "")
    for agent_key, agent_name in AgentLinkManager.AGENT_NAMES.items():
        host.dialogue_scope_select.addItem(f"{agent_name} 专属文案", agent_key)
    # 自定义 Agent 也支持专属层（跟随 agent_link.custom_agents）
    for item in (agent_link_cfg.get("custom_agents") or []):
        if isinstance(item, dict) and str(item.get("key") or "").strip():
            host.dialogue_scope_select.addItem(
                f"{str(item.get('name') or item.get('key'))} 专属文案", str(item["key"]).strip())
    # 记住并恢复上次编辑层（设置页保存时写 dialogue_last_scope；未知值回落全局）
    initial_scope = str(host.config.get("dialogue_last_scope", "") or "")
    if host.dialogue_scope_select.findData(initial_scope) < 0:
        initial_scope = ""
    host.dialogue_scope_select.setCurrentData(initial_scope)
    host._dialogue_scope = initial_scope  # 当前编辑层（""=global）

    host.dialogue_phrase_edits: dict[str, QPlainTextEdit] = {}
    for key in phrase_keys():
        edit = QPlainTextEdit(host)
        raw_value = preset_global.get(key, "")
        if isinstance(raw_value, list):
            edit.setPlainText("\n".join(str(item) for item in raw_value if isinstance(item, str)))
        else:
            edit.setPlainText(str(raw_value or ""))
        edit.setMinimumHeight(48)
        edit.setMaximumHeight(120)
        hint = dialogue_params_hint(key)
        if hint:
            placeholder = "留空使用基础模式台词；本事件支持：" + hint
        else:
            placeholder = "留空使用基础模式台词；本事件无可替换参数"
        edit.setPlaceholderText(placeholder)
        host.dialogue_phrase_edits[key] = edit

    # 每个 scope 的编辑缓冲快照（切换时 flush/load）
    host._dialogue_scope_buffer: dict[str, dict[str, str]] = {}
    host._dialogue_scope_buffer[""] = {
        key: edit.toPlainText() for key, edit in host.dialogue_phrase_edits.items()
    }
    for agent_key, agent_events in preset_agents.items():
        if not isinstance(agent_events, dict):
            continue
        host._dialogue_scope_buffer[str(agent_key)] = {
            key: ("\n".join(str(i) for i in value) if isinstance(value, list) else str(value or ""))
            for key, value in agent_events.items()
        }
    if host._dialogue_scope:
        # 恢复上次编辑层：把该层缓冲载入编辑框（行可见性等对话框建完行后再收敛）
        _load_dialogue_scope_into_editors(host, host._dialogue_scope)
    host.dialogue_scope_select.currentIndexChanged.connect(host._on_dialogue_scope_changed)

    host.dialogue_template_import_edit = QPlainTextEdit(host)
    host.dialogue_template_import_edit.setObjectName("dialogueTemplateImportEdit")
    host.dialogue_template_import_edit.setPlaceholderText(
        "粘贴 persona-phrases/v1 JSON 模板到这里，然后点击“导入模板”"
    )
    host.dialogue_template_import_edit.setMinimumHeight(92)
    host.dialogue_template_import_edit.setMaximumHeight(180)
    host.dialogue_template_export_btn = QPushButton("一键复制模板", host)
    host.dialogue_template_export_btn.setObjectName("dialogueTemplateExportButton")
    host.dialogue_template_export_btn.clicked.connect(host._export_dialogue_template)
    host.dialogue_template_import_btn = QPushButton("导入模板", host)
    host.dialogue_template_import_btn.setObjectName("dialogueTemplateImportButton")
    host.dialogue_template_import_btn.clicked.connect(host._import_dialogue_template_json)
    host.dialogue_template_actions = QWidget(host)
    dialogue_template_actions_layout = QVBoxLayout(host.dialogue_template_actions)
    dialogue_template_actions_layout.setContentsMargins(0, 0, 0, 0)
    dialogue_template_actions_layout.setSpacing(6)
    dialogue_template_actions_layout.addWidget(host.dialogue_template_import_edit)
    dialogue_template_buttons = QHBoxLayout()
    dialogue_template_buttons.setContentsMargins(0, 0, 0, 0)
    dialogue_template_buttons.addWidget(host.dialogue_template_export_btn)
    dialogue_template_buttons.addWidget(host.dialogue_template_import_btn)
    dialogue_template_actions_layout.addLayout(dialogue_template_buttons)
    host.agent_sound_check = ToggleSwitch(host)
    host.agent_sound_check.setChecked(bool(agent_link_cfg.get("sound_enabled", False)))

    # 辅助构建包含“开关+路径选择+试听”的组合控件
    def _build_agent_event_row(evt_key: str, default_builtin: str) -> tuple[QWidget, ToggleSwitch, ResourcePathPicker, QPushButton]:
        toggle = ToggleSwitch(host)
        toggle.setChecked(bool(agent_link_cfg.get(f"sound_{evt_key}_enabled", True)))
        path_val = str(agent_link_cfg.get(f"sound_{evt_key}_path") or default_builtin)
        picker = ResourcePathPicker(path_val, name_filter=AUDIO_NAME_FILTER, parent=host)
        preview_btn = QPushButton("试听", host)
        preview_btn.setIcon(vector_widget_icon(preview_btn, "sound", 14))
        preview_btn.setFixedWidth(72)
        preview_btn.clicked.connect(lambda _, k=evt_key: host._preview_agent_sound(k))
        container = ResponsiveToggleActionRow(toggle, picker, preview_btn, host)
        return container, toggle, picker, preview_btn

    (host.agent_sound_start_widget, host.agent_sound_start_check,
     host.agent_sound_start_picker, host.agent_sound_start_preview) = _build_agent_event_row("start", "builtin:agent-start")

    (host.agent_sound_done_widget, host.agent_sound_done_check,
     host.agent_sound_done_picker, host.agent_sound_done_preview) = _build_agent_event_row("done", "builtin:agent-done")

    (host.agent_sound_error_widget, host.agent_sound_error_check,
     host.agent_sound_error_picker, host.agent_sound_error_preview) = _build_agent_event_row("error", "builtin:agent-error")

    host.agent_sound_volume_spin = BrowserSpinBox(host)
    host.agent_sound_volume_spin.setRange(0, 100)
    host.agent_sound_volume_spin.setSuffix(" %")
    agent_vol = float(agent_link_cfg.get("sound_volume", 0.65))
    host.agent_sound_volume_spin.setValue(int(round(agent_vol * 100)))

    host.agent_sound_cooldown_spin = BrowserDoubleSpinBox(host)
    host.agent_sound_cooldown_spin.setRange(0.0, 30.0)
    host.agent_sound_cooldown_spin.setSingleStep(0.5)
    host.agent_sound_cooldown_spin.setDecimals(1)
    host.agent_sound_cooldown_spin.setSuffix(" 秒")
    host.agent_sound_cooldown_spin.setValue(float(agent_link_cfg.get("sound_cooldown_seconds", 2.0)))

    host.agent_sound_check.toggled.connect(host._update_agent_sound_controls)
    host.agent_sound_check.toggled.connect(host._apply_agent_sound_enabled_now)
    host.agent_sound_start_check.toggled.connect(lambda: host._update_agent_sound_subcontrols())
    host.agent_sound_done_check.toggled.connect(lambda: host._update_agent_sound_subcontrols())
    host.agent_sound_error_check.toggled.connect(lambda: host._update_agent_sound_subcontrols())

    # 待办提醒：偏好三键（条目在右键菜单「待办提醒」面板中管理）
    host.todo_reminder_check = ToggleSwitch(host)
    host.todo_reminder_check.setChecked(bool(host.config.get("todo_reminder_enabled", True)))
    host.todo_reminder_lead_spin = BrowserSpinBox(host)
    host.todo_reminder_lead_spin.setRange(0, 60)
    host.todo_reminder_lead_spin.setSuffix(" 分钟")
    host.todo_reminder_lead_spin.setValue(int(host.config.get("todo_reminder_lead_minutes", 5) or 0))
    host.todo_reminder_speak_check = ToggleSwitch(host)
    host.todo_reminder_speak_check.setChecked(bool(host.config.get("todo_reminder_speak", False)))

    appearance = host.config.get("context_menu_appearance", DEFAULT_CONTEXT_MENU_APPEARANCE)
    host.menu_theme_select = ModernSelect(host, width=132)
    for label, value in (("跟随系统", "system"), ("浅色", "light"), ("深色", "dark")):
        host.menu_theme_select.addItem(label, value)
    host.menu_theme_select.setCurrentData(appearance.get("theme", "system"))
    host.menu_density_select = ModernSelect(host, width=132)
    for label, value in (("紧凑", "compact"), ("标准", "standard"), ("宽松", "spacious")):
        host.menu_density_select.addItem(label, value)
    host.menu_density_select.setCurrentData(appearance.get("density", "standard"))
    host.menu_radius_select = ModernSelect(host, width=112)
    for radius in (8, 12, 16, 18):
        host.menu_radius_select.addItem(f"{radius} px", radius)
    host.menu_radius_select.setCurrentData(int(appearance.get("corner_radius", 12)))
    host.menu_font_select = ModernSelect(host, width=172)
    host.menu_font_select.addItem("系统默认", "system")
    host._menu_fonts_populated = False
    current_font = str(appearance.get("ui_font") or "system")
    if current_font != "system":
        # 保留当前配置值无需枚举字体库，确保用户未展开选择器直接保存时
        # 不会把自定义字体静默重置为 system。
        host.menu_font_select.addItem(current_font, current_font)
    host.menu_font_select.setCurrentData(current_font)
    # Windows 字体较多时首次枚举可阻塞数秒。零延迟定时器仍会在
    # 设置窗口首帧绘制前运行，因此改为仅在用户真正展开字体选择器时加载。
    host.menu_font_select.aboutToShowPopup.connect(host._populate_menu_fonts)
    host.menu_font_size_select = ModernSelect(host, width=112)
    for size in range(10, 19):
        host.menu_font_size_select.addItem(f"{size} px", size)
    host.menu_font_size_select.setCurrentData(int(appearance.get("ui_font_size", 13)))
    host.menu_translucent_check = ToggleSwitch(host)
    host.menu_translucent_check.setChecked(bool(appearance.get("translucent", True)))
    host.menu_opacity_spin = BrowserDoubleSpinBox(host)
    host.menu_opacity_spin.setRange(0.72, 1.0)
    host.menu_opacity_spin.setSingleStep(0.02)
    host.menu_opacity_spin.setDecimals(2)
    host.menu_opacity_spin.setValue(float(appearance.get("opacity", 0.94)))

    def color_picker(key: str) -> ColorPicker:
        return ColorPicker(str(appearance.get(key) or DEFAULT_CONTEXT_MENU_APPEARANCE[key]), host)

    host.light_background_picker = color_picker("light_background")
    host.light_foreground_picker = color_picker("light_foreground")
    host.light_hover_picker = color_picker("light_hover")
    host.dark_background_picker = color_picker("dark_background")
    host.dark_foreground_picker = color_picker("dark_foreground")
    host.dark_hover_picker = color_picker("dark_hover")

    egg = host.config.get("menu_easter_egg", DEFAULT_MENU_EASTER_EGG)
    host.egg_enabled_check = ToggleSwitch(host)
    host.egg_enabled_check.setChecked(bool(egg.get("enabled", True)))
    host.egg_title_edit = _line_edit(str(egg.get("title") or "厉害了我的鲸"), width=240)
    host.egg_hint_edit = _line_edit(str(egg.get("hint") or "请点击"), width=160)
    avatar = resolve_fun_asset(egg.get("avatar"), oijingjing_image_path())
    image_dir = resolve_fun_asset(egg.get("image_dir"), oijingjing_image_path().parent)
    host.egg_avatar_picker = ResourcePathPicker(str(avatar.resolve()), parent=host)
    host.egg_image_dir_picker = ResourcePathPicker(
        str(image_dir.resolve()), directory=True, image_preview=True, parent=host,
    )

# ------------------------------------------------------------ 主动识屏
    if platform_facts.is_windows() and host.include_ai:
        host._build_proactive_controls()


# ------------------------------------------------------------ 灵动岛联动控制器


def _update_island_controls(host, enabled: bool) -> None:
    host._set_setting_rows_visible((
        "dynamic_island_icon", "dynamic_island_name", "dynamic_island_info",
        "dynamic_island_status", "dynamic_island_info_mode",
        "dynamic_island_style", "dynamic_island_opacity", "dynamic_island_accent",
        "dynamic_island_icon_value",
        "dynamic_island_custom_text", "dynamic_island_click_action",
        "dynamic_island_event_effects", "dynamic_island_edge_dock",
        "dynamic_island_collision", "dynamic_island_hidden_chat",
    ), enabled, dependency="island_enabled")
    _update_island_icon_controls(host, host.island_icon_check.isChecked())
    _update_island_info_controls(host, host.island_info_check.isChecked())


def _update_island_icon_controls(host, enabled: bool) -> None:
    host._set_setting_rows_visible(
        ("dynamic_island_icon_value",),
        enabled,
        dependency="island_show_icon",
    )


def _update_island_info_controls(host, enabled: bool) -> None:
    host._set_setting_rows_visible(
        ("dynamic_island_info_mode", "dynamic_island_custom_text"),
        enabled,
        dependency="island_show_info",
    )
    _update_island_custom_text(host)


def _update_island_custom_text(host, _index: int | None = None) -> None:
    host._set_setting_rows_visible(
        ("dynamic_island_custom_text",),
        host.island_info_mode_select.currentData() == "custom",
        dependency="island_info_mode",
    )


# ------------------------------------------------------------ 台词模板控制器
# 从 ModernSettingsDialog 外迁（host-based）：逻辑以 host 为参数驻留本模块，
# 对话框保留同名薄委托方法，兼容既有调用与测试 patch（tests 直接调
# dialog._import_dialogue_template_json / _current_dialogue_template 等）。


def _dialogue_flush_scope(host, scope: str | None = None) -> None:
    """把当前编辑区的文本快照写回 scope buffer（切换/保存前调用）。

    scope 缺省取内部追踪的当前层（host._dialogue_scope），而不是
    select.currentData()——切换信号触发时下拉已是新值，用它 flush 会把
    编辑内容误写进目标层。
    """
    if not hasattr(host, "dialogue_scope_select") or not hasattr(host, "dialogue_phrase_edits"):
        return
    scope = host._dialogue_scope if scope is None else scope
    host._dialogue_scope_buffer[str(scope)] = {
        key: edit.toPlainText() for key, edit in host.dialogue_phrase_edits.items()
    }


def _load_dialogue_scope_into_editors(host, scope: str) -> None:
    """把某层缓冲载入全部编辑框（未配置的事件留空 = 沿用 global/内置）。"""
    buf = host._dialogue_scope_buffer.get(scope) or {}
    for key, edit in host.dialogue_phrase_edits.items():
        edit.setPlainText(str(buf.get(key, "") or ""))


def _apply_dialogue_scope_rows(host) -> None:
    """Agent 专属层只显示该层可定制（Agent 路由）事件，公共事件行隐藏。

    global 层（""）显示全部事件。行尚未构建（对话框 __init__ 中途）时静默跳过。
    """
    scope = str(getattr(host, "_dialogue_scope", "") or "")
    if not hasattr(host, "dialogue_phrase_edits"):
        return
    show_all = scope == ""
    for key in host.dialogue_phrase_edits:
        row = host.findChild(SettingRow, f"settingRow_dialogue_{key}")
        if row is None:
            continue
        if show_all:
            row.setVisible(True)
            continue
        if key in PUBLIC_DIALOGUE_EVENTS:
            row.setVisible(False)


def _on_dialogue_scope_changed(host, index: int) -> None:
    """切换 global/某 Agent 专属文案编辑层：flush 当前层后载入目标层内容。"""
    if not hasattr(host, "dialogue_scope_select"):
        return
    _dialogue_flush_scope(host)
    target = str(host.dialogue_scope_select.currentData() or "")
    host._dialogue_scope = target
    _load_dialogue_scope_into_editors(host, target)
    _apply_dialogue_scope_rows(host)


def _dialogue_scope_values(host, scope: str) -> dict[str, list[str]]:
    """scope buffer 某层的非空事件 → list[str]（供保存/导出）。"""
    buf = host._dialogue_scope_buffer.get(scope) or {}
    return {
        key: [line.strip() for line in str(text).splitlines() if line.strip()]
        for key, text in buf.items()
        if str(text or "").strip()
    }


def _dialogue_phrase_values(host) -> dict[str, list[str]]:
    return _dialogue_scope_values(host, "")


def _current_dialogue_template(host) -> dict:
    # 导出 = 纯字段参考模板：phrases 一律留空（不携带当前已配置的台词），
    # 供 AI 依角色卡从零撰写；当前台词如需备份请直接复制编辑框内容。
    # agents：为「全部 Agent（含自定义）」各生成一层事件脚手架（值空 = 沿用
    # global/内置），让 AI 能逐个 Agent 单独配台词。
    agent_keys = [
        str(host.dialogue_scope_select.itemData(index) or "")
        for index in range(host.dialogue_scope_select.count())
    ]
    agent_keys = [key for key in agent_keys if key]
    return build_persona_template({
        "dialogue_mode": host.dialogue_mode_select.currentData() or "legacy",
        "dialogue_phrases": {},
    }, agent_keys=agent_keys or None)


def _export_dialogue_template(host) -> None:
    """Export the complete current template to the clipboard (no file dialog)."""
    try:
        clipboard = QApplication.clipboard()
        if clipboard is None:
            raise RuntimeError("系统剪贴板不可用")
        clipboard.setText(json.dumps(_current_dialogue_template(host), ensure_ascii=False, indent=2) + "\n")
    except Exception as exc:
        QMessageBox.warning(host, "导出失败", f"无法写入系统剪贴板：{exc}")
        return
    QMessageBox.information(
        host, "导出成功",
        "模板已复制到剪贴板：可直接粘贴给 AI 依角色卡改写，"
        "或粘贴回「导入模板」输入框一键导回。",
    )


def _import_dialogue_template_json(host) -> None:
    """Import a complete persona template from the inline JSON editor."""
    raw = host.dialogue_template_import_edit.toPlainText().strip()
    if not raw:
        QMessageBox.warning(host, "导入失败", "请先粘贴 JSON 模板。")
        return
    try:
        document = json.loads(raw)
        if not isinstance(document, dict):
            raise ValueError("模板根节点必须是 JSON 对象")
        template_name = str(document.get("template", "") or "")
        if template_name and not template_name.startswith("persona-phrases/"):
            raise ValueError("不是兼容的 persona-phrases 模板")
        phrases = document.get("phrases")
        if not isinstance(phrases, dict):
            phrases = document.get("dialogue_phrases")
        if not isinstance(phrases, dict):
            raise ValueError("模板缺少 phrases 对象")
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        QMessageBox.warning(host, "导入失败", f"JSON 模板无效：{exc}")
        return
    for key, edit in host.dialogue_phrase_edits.items():
        value = phrases.get(key, "")
        if isinstance(value, list):
            edit.setPlainText("\n".join(str(item) for item in value if isinstance(item, str)))
        elif value is not None:
            edit.setPlainText(str(value))
    # entries[].phrases 兜底：顶层 phrases 缺失/为空的 key 用 entries 补齐
    #（顶层有内容时以顶层为准，不被 entries 覆盖）。
    entries = document.get("entries")
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            edit = host.dialogue_phrase_edits.get(str(entry.get("key") or "").strip())
            if edit is None:
                continue
            current = phrases.get(entry["key"])
            has_top = (
                (isinstance(current, list) and any(isinstance(i, str) and i.strip() for i in current))
                or (isinstance(current, str) and current.strip())
            )
            if has_top or edit.toPlainText().strip():
                continue
            value = entry.get("phrases")
            if isinstance(value, list):
                text = "\n".join(str(item) for item in value if isinstance(item, str) and item.strip())
                if text:
                    edit.setPlainText(text)
    host.dialogue_mode_select.setCurrentData("custom")
    # agents delta（整体导入）：写入 scope buffer，供切换专属层编辑
    _dialogue_flush_scope(host)
    raw_agents = document.get("agents")
    if isinstance(raw_agents, dict):
        for agent_key, agent_events in raw_agents.items():
            if not isinstance(agent_events, dict):
                continue
            host._dialogue_scope_buffer[str(agent_key)] = {
                str(k): ("\n".join(str(i) for i in v) if isinstance(v, list) else str(v or ""))
                for k, v in agent_events.items()
            }
    host.dialogue_template_import_edit.clear()
    QMessageBox.information(host, "导入成功", "已导入全部弹窗内容模板；点击“保存并退出”后生效。")
