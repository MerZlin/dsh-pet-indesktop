# -*- coding: utf-8 -*-
"""设置页「功能」——功能模块的启用/停用卡片（**重启后生效**）。

**为什么单独成模块**：``modern_settings_dialog.py`` 有硬行数预算且明文规定
「再往上帝类里塞新页面时只许降不涨」。对话框里只留接线（构造 + 保存委托），
页面本体在这里（与 ``character_packs_page`` 同规）。

**staged 语义**：卡片上的开关只改内存里的 pending 集，不碰配置；对话框的
``_write_config`` 在统一 save 之前调 :meth:`FeaturesPage.write_to_config`，
由它把 pending 集与盘上「下次启动」值（``feature_activation.pending_enabled``）
比较——不同才 ``config.set``，复用统一保存链。取消/关窗不保存即丢弃，
不存在「即点即写」。本次运行的功能不受本页影响（激活快照在启动早期冻结），
页面上如实写「重启后生效」。

**卡片不是 SettingRow**：启用/停用不是逐键偏好而是整模块的激活选择（一个键装
17 个模块的集合，4.5 起；4.4.0 时是 16 个），套 SettingRow 会被「每个设置行必须
归属某个域」的契约当成漏登记的设置项——与角色包卡片的 ``_InfoRow`` 同一理由。

**两个按钮各管一件事**（2026-10-23 门控体验完善）：被阻断的卡上「一并开启」补
缺失的硬依赖（只改 pending 集）；每张卡上「重置此项设置」把该模块拥有的设置行
改回默认值（范围与默认值都取自 ``settings_default_marks``，不另造一套）。两者
都不改变「是否启用」这个判断——那是卡右边的开关。
"""
from __future__ import annotations

import logging

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout, QWidget)

from .feature_activation import CURRENT_VERSION, pending_enabled
from .features import (CATEGORY_INTELLIGENCE, CATEGORY_ORDER, FEATURES,
                       all_features, hard_dependency_closure,
                       normalize_enabled, resolve_dependencies)
from . import settings_default_marks
from .settings_widgets import SettingsSection, ToggleSwitch

log = logging.getLogger(__name__)

#: 「推荐套件」：一键勾上的模块（纯 UI 捷径，改的就是 pending 集）。
#:
#: 口径（2026-11-30 用户裁定）：**智能整块** + 灵动岛 / 快捷启动 / 待办提醒。
#: 语音、天气、节日这类是可选小玩意，不进推荐。智能那一块按分组**推**出来而不是
#: 再列一遍 id：模块表是「谁属于智能」的唯一真相，抄一份就会在加模块时漂移。
#: 顺序取 ``all_features()``（功能页卡片的呈现顺序），不另立一套排序。
RECOMMENDED_EXTRA: tuple[str, ...] = ("todo", "dynamic_island", "quick_launch")
RECOMMENDED_SUITE: tuple[str, ...] = tuple(
    spec.id for spec in all_features()
    if spec.category == CATEGORY_INTELLIGENCE or spec.id in RECOMMENDED_EXTRA
)

#: 顶部说明条（如实写：本页改动重启才生效，本次运行不受影响）。
INFO_LINE = "勾选的功能重启桌宠后生效；没勾的功能不会出现菜单和设置，后台也不会运行。"
RESTART_NOTE = "重启后生效：本页的改动只写进配置，重启桌宠后才生效；当前正在运行的功能不受影响。"
CORE_NOTE = ("始终开启的核心能力（不可关闭）：动画播放与素材角色、拖拽/点击/碰撞/弹弓互动、"
             "自言自语（文字气泡）、多桌宠、全局快捷键、菜单自定义、设置与更新。"
             "直播捕获与跨屏是既有设置项，以卡片形式列在下方（可关闭）。")
#: 被阻断模块卡上的原因行：说**模块名**（用户词汇），不说「依赖」「requires」这类实现词。
BLOCKED_NEEDS_TEMPLATE = "需要同时开启：{names}"
#: 一并勾上缺失功能的动作文案（与原因行成对：原因说缺什么，按钮说怎么办）。
ENABLE_DEPS_TEXT = "一并开启"
ENABLE_DEPS_TOOLTIP = "把它需要的功能一起勾上；重启桌宠后两者一起生效。"
#: 模块级重置：只回默认值，不动启用状态（「启用与否」是这张卡右边的开关）。
RESET_MODULE_TEXT = "重置此项设置"
RESET_MODULE_TOOLTIP = (
    "把「{name}」的设置项改回默认值；不改变是否启用。保存时机跟各设置项自己的"
    "语义一致：即时生效的会立刻写入，其余随设置窗关闭保存。"
)



def _badge_text(spec) -> str:
    badges = []
    if spec.needs_network:
        badges.append("联网")
    if spec.needs_paid:
        badges.append("可能要花钱/凭据")
    if spec.needs_external_process:
        badges.append("会拉起外部程序")
    return " · ".join(badges)


class FeatureCard(QFrame):
    """一个功能模块一张卡（复用 ``settingsCard`` 样式令牌）。

    布局：左 名称+徽标 / 一句话说明 / 依赖提示行，右侧开关。
    ``label`` / ``hint_label`` 与 SettingRow 同形暴露（搜索/可访问性的既有口径）。
    """

    def __init__(self, spec, parent=None):
        super().__init__(parent)
        self.spec = spec
        self.setObjectName(f"featureCard_{spec.id}")
        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(12)

        main = QVBoxLayout()
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(8)
        self.label = QLabel(spec.name, self)
        self.label.setObjectName("settingLabel")
        head.addWidget(self.label, 0)
        badge = _badge_text(spec)
        if badge:
            badge_label = QLabel(badge, self)
            badge_label.setObjectName("settingHint")
            head.addWidget(badge_label, 0)
        head.addStretch(1)
        main.addLayout(head)
        self.hint_label = QLabel(spec.desc, self)
        self.hint_label.setObjectName("settingHint")
        self.hint_label.setWordWrap(True)
        main.addWidget(self.hint_label)
        if spec.entry_names:
            # 「对应：」行——关掉这张卡后具体哪些东西会消失（用户词汇，不列动作 id）
            entries = QLabel("对应：" + "、".join(spec.entry_names), self)
            entries.setObjectName("settingHint")
            entries.setWordWrap(True)
            main.addWidget(entries)
        self.dep_hint = QLabel("", self)
        self.dep_hint.setObjectName("settingHint")
        self.dep_hint.setWordWrap(True)
        self.dep_hint.setVisible(False)
        main.addWidget(self.dep_hint)
        # 本卡被阻断时的原因行 + 「一并开启」按钮（点击即懂：先说缺什么，再给一步动作）。
        # 分行而不是并排：并排时原因行只剩自身最小宽度，会把功能名从中间折断
        # （实测「需要同时开启：「AI / 对话」」），而这两句本来就是先读原因、再点按钮。
        self.blocked_hint = QLabel("", self)
        self.blocked_hint.setObjectName("settingHint")
        self.blocked_hint.setWordWrap(True)
        self.blocked_hint.setVisible(False)
        main.addWidget(self.blocked_hint)
        self.enable_deps_button = QPushButton(ENABLE_DEPS_TEXT, self)
        self.enable_deps_button.setObjectName(f"featureEnableDeps_{spec.id}")
        self.enable_deps_button.setToolTip(ENABLE_DEPS_TOOLTIP)
        self.enable_deps_button.setAutoDefault(False)
        self.enable_deps_button.setDefault(False)
        self.enable_deps_button.setAccessibleName(f"一并开启{spec.name}需要的功能")
        self.enable_deps_button.setVisible(False)
        main.addWidget(self.enable_deps_button, 0, Qt.AlignmentFlag.AlignLeft)
        outer.addLayout(main, 1)

        self.toggle = ToggleSwitch(self)
        self.toggle.setObjectName(f"featureToggle_{spec.id}")
        self.toggle.setAccessibleName(f"启用{spec.name}")
        outer.addWidget(self.toggle, 0, Qt.AlignmentFlag.AlignTop)

        # 模块级「重置此项设置」：只把本模块拥有的设置行改回默认（不动启用状态）。
        # 默认收起——模块停用/本构建没有它的行时无行可重置，不该给一个点了没反应的按钮。
        self.reset_button = QPushButton(RESET_MODULE_TEXT, self)
        self.reset_button.setObjectName(f"featureReset_{spec.id}")
        self.reset_button.setToolTip(RESET_MODULE_TOOLTIP.format(name=spec.name))
        self.reset_button.setAutoDefault(False)
        self.reset_button.setDefault(False)
        self.reset_button.setAccessibleName(f"把「{spec.name}」的设置项改回默认值")
        self.reset_button.setVisible(False)
        main.addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignLeft)

    def set_reset_available(self, available: bool) -> None:
        """本模块有可重置的设置行时才露出「重置此项设置」。"""
        self.reset_button.setVisible(bool(available))

    def set_dep_hint(self, text: str) -> None:
        self.dep_hint.setText(text)
        self.dep_hint.setVisible(bool(text))

    def set_blocked(self, names: tuple[str, ...]) -> None:
        """本卡自己的硬依赖缺人：写明缺谁，并露出「一并开启」。

        ``names`` 是缺失模块的**用户向名称**（`FeatureSpec.name`），空元组 = 不阻断。
        """
        text = BLOCKED_NEEDS_TEMPLATE.format(
            names="、".join(f"「{name}」" for name in names)) if names else ""
        self.blocked_hint.setText(text)
        self.blocked_hint.setVisible(bool(text))
        self.enable_deps_button.setVisible(bool(text))


class FeaturesPage(QWidget):
    """「功能」域内容：说明条 + 快捷按钮 + 按分组的功能卡片。"""

    def __init__(self, dialog):
        super().__init__(dialog)
        self.setObjectName("settingsFeaturesPage")
        self._dialog = dialog
        self._pending: list[str] = list(pending_enabled(dialog.config))
        self._cards: dict[str, FeatureCard] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(18)

        info = QFrame(self)
        info.setObjectName("settingsCard")
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(14, 12, 14, 12)
        info_layout.setSpacing(6)
        info_line = QLabel(INFO_LINE, info)
        info_line.setObjectName("settingLabel")
        info_line.setWordWrap(True)
        info_layout.addWidget(info_line)
        restart = QLabel(RESTART_NOTE, info)
        restart.setObjectName("settingHint")
        restart.setWordWrap(True)
        info_layout.addWidget(restart)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        for text, slot, name in (
            ("推荐套件", self._apply_recommended, "featurePresetRecommended"),
            ("全部开启", self._enable_all, "featureEnableAll"),
            ("全部关闭", self._disable_all, "featureDisableAll"),
        ):
            button = QPushButton(text, info)
            button.setObjectName(name)
            button.setAutoDefault(False)
            button.setDefault(False)
            button.clicked.connect(slot)
            buttons.addWidget(button, 0)
        buttons.addStretch(1)
        info_layout.addLayout(buttons)
        layout.addWidget(info)

        # 模块级重置的范围先算一次：模块停用（行未构造）时无行可重置 → 入口收起
        resettable = settings_default_marks.owned_rows_by_feature(dialog)
        by_category: dict[str, list] = {}
        for spec in all_features():
            card = FeatureCard(spec, self)
            card.toggle.setChecked(spec.id in self._pending)
            card.toggle.toggled.connect(
                lambda checked, fid=spec.id: self._on_card_toggled(fid, checked))
            card.enable_deps_button.clicked.connect(
                lambda _checked=False, fid=spec.id: self._enable_dependencies(fid))
            card.set_reset_available(bool(resettable.get(spec.id)))
            card.reset_button.clicked.connect(
                lambda _checked=False, fid=spec.id: self._reset_module(fid))
            self._cards[spec.id] = card
            by_category.setdefault(spec.category, []).append(card)
        # 组顺序跟随 all_features() 的分组序；未登记的新分组排到末尾，不静默丢弃
        # （与 features._sort_key 同口径）。
        ordered = [c for c in CATEGORY_ORDER if c in by_category]
        ordered += [c for c in by_category if c not in CATEGORY_ORDER]
        for category in ordered:
            layout.addWidget(SettingsSection(category, by_category[category], self))

        # 核心能力说明区：让用户知道「不拆的是哪些」（不可关闭，仅供说明）
        core = QLabel(CORE_NOTE, self)
        core.setObjectName("settingHint")
        core.setWordWrap(True)
        layout.addWidget(core)

        layout.addStretch(1)
        self._refresh_dep_hints()

    # ------------------------------------------------------------ pending 集
    def pending(self) -> list[str]:
        """当前内存里的「下次启动」启用集（未落盘）。"""
        return list(self._pending)

    def _on_card_toggled(self, feature_id: str, checked: bool) -> None:
        if checked and feature_id not in self._pending:
            self._pending.append(feature_id)
        elif not checked and feature_id in self._pending:
            self._pending.remove(feature_id)
        self._refresh_dep_hints()

    def _set_pending(self, enabled: list[str]) -> None:
        self._pending = [fid for fid in enabled if fid in FEATURES]
        for fid, card in self._cards.items():
            card.toggle.blockSignals(True)
            card.toggle.setChecked(fid in self._pending)
            card.toggle.blockSignals(False)
        self._refresh_dep_hints()

    def _apply_recommended(self) -> None:
        self._set_pending(list(RECOMMENDED_SUITE))

    def _enable_all(self) -> None:
        self._set_pending([spec.id for spec in all_features()])

    def _disable_all(self) -> None:
        self._set_pending([])

    # ------------------------------------------------------------ 模块级重置
    def _reset_module(self, feature_id: str) -> None:
        """「重置此项设置」：只把该模块拥有的设置行改回默认值。

        范围由 ``settings_default_marks.owned_rows_by_feature`` 判定（与逐行「已修改」
        标记同一份行→配置键映射、同一个默认值来源），本页不另造一套。只改控件值：
        落盘跟各行自己的保存时机走（即时生效型立刻写，其余随设置窗关闭保存）。
        """
        count = settings_default_marks.reset_feature_settings(self._dialog, feature_id)
        log.info("功能页：重置模块「%s」的设置项 %d 行", feature_id, count)

    # ------------------------------------------------------------ 依赖提示
    def _enable_dependencies(self, feature_id: str) -> None:
        """「一并开启」：把该模块缺失的硬依赖（含传递闭包）一次勾上。

        勾的是 pending 集（与本页其它捷径同一语义：重启后生效），不写配置；
        blocked 模块本身保持勾选——用户要的是"开得了"，不是"被改回没勾"。
        """
        for dep in hard_dependency_closure(feature_id):
            card = self._cards.get(dep)
            if card is not None and not card.toggle.isChecked():
                card.toggle.setChecked(True)  # 走 toggled 信号，pending 集随之更新
        if not self._cards[feature_id].toggle.isChecked():
            self._cards[feature_id].toggle.setChecked(True)
        self._refresh_dep_hints()

    def _refresh_dep_hints(self) -> None:
        """如实显示硬依赖，两个方向各说各的：

        - **被依赖者**卡下：「「文件解读」需要它才能用」——关掉它会让谁停摆；
        - **被阻断者**卡上：「需要同时开启：「AI 对话」」+「一并开启」——我缺谁、
          一键怎么补（点击即懂）。

        保存不强制拦（blocked 模块运行时自然不可用），但 UI 不许装没看见。
        """
        blocked = resolve_dependencies(self._pending).blocked
        for fid, card in self._cards.items():
            dependents = [FEATURES[other].name
                          for other, missing in blocked.items() if fid in missing]
            text = "、".join(f"「{name}」" for name in dependents) + "需要它才能用" \
                if dependents else ""
            card.set_dep_hint(text)
            card.set_blocked(tuple(FEATURES[dep].name for dep in blocked.get(fid, ())))

    # ------------------------------------------------------------ 保存
    def write_to_config(self, config) -> None:
        """把 pending 集写进 ``config``（**不自己 save**，复用对话框的统一保存链）。

        有改动才 ``config.set``（未改动不碰——避免无谓写盘触发主进程 watcher）。
        盘上已判定的未知模块 ID（降级/再升级场景）原样保留在启用集末尾
        （SPEC §4「未知 ID 不执行但保留」）；形状损坏的值在用户**未改动**时一字不动，
        用户改了就按用户的明确选择整值提交。
        """
        if set(self._pending) == set(pending_enabled(config)):
            return
        unknown: list[str] = []
        raw = config.data.get("feature_activation")
        if isinstance(raw, dict) and isinstance(raw.get("enabled"), list):
            try:
                _known, unknown = normalize_enabled(raw["enabled"])
            except ValueError:
                # 元素级损坏：用户的明确选择覆盖损坏值（等价于 write_enabled 的口径）
                log.info("功能模块激活：启用列表元素损坏，按功能页的明确选择重写")
                unknown = []
        enabled = list(dict.fromkeys([*self._pending, *unknown]))
        config.set("feature_activation", {"version": CURRENT_VERSION, "enabled": enabled})


def build_content(dialog) -> QWidget:
    """构造「功能」页内容（由设置对话框调用，保存走对话框的统一写回）。"""
    return FeaturesPage(dialog)
