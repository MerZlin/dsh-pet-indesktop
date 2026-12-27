# -*- coding: utf-8 -*-
"""设置页「动作音效包」面板：导入（目录/zip）+ 逐段试听（issue #344b）。

**为什么整块住在这里**：``modern_settings_dialog.py`` 的行数余量是 **0**
（2694/2694，``tests/test_architecture.py`` 的行数预算盯着），任何新职责都必须先
落到 ``pet/settings_domains/`` 或 owning module。这个面板是一次"面"的装配 + 三个
动作（导入 / 试听 / 停止），与 ``island_icon.py`` 同一种归属：它是设置页的一段界面，
不是新的一级能力。

**三个动作各自的归属**：

- **导入**：判定与拷贝全在 ``pet/action_sound_pack.py``（Qt-free，可单测）。本面板
  只做"选一个目录/zip → 调它 → 把 ``ImportResult`` 逐条显示出来"。导入落在用户
  自定义覆盖层（``<配置目录>/sounds/actions/``），运行时索引自带 5 秒保鲜期，
  所以面板明写"最多 5 秒后生效、不用重启"——不能假装它立刻生效（那是另一种说谎）。
- **试听/停止**：全在 ``pet/action_sound_audition.py``（Qt-free，构造面里没有
  config、没有播放器）。本面板只把"哪一段"和"当前音量"递进去。**试听不看开关**：
  ``action_sound_enabled`` 出厂是关的，用户正是要在打开之前先听一段。
- **可核对**：状态行（几段）+ 导入结果原文（装了什么 / 拒绝了什么，逐条）两处都在
  面板上，用户不必去翻日志。**不另挂一整块常显的索引导出**：版面留给列表本身，
  "我刚导入的东西进去没有"由导入后那一屏原文和列表回答（A12 精简）。

**不新增任何持久键**：导入写的是文件与 ``manifest.json``（素材面），试听不写任何
东西。所以设置侧的准入记录里这一条属于"导航/命令面"，不是新偏好。
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import action_sound, action_sound_pack
from ..action_sound_audition import ActionSoundAudition, AuditionOutcome

log = logging.getLogger("pet.settings_domains.sound_pack")

#: 面板顶部那一行状态（几段）的 objectName（设置搜索/用例按它找）
STATUS_OBJECT_NAME = "soundPackStatus"
#: 导入结果原文（拒绝/忽略逐条）
RESULT_OBJECT_NAME = "soundPackResult"
#: 逐段试听列表的容器
LIST_OBJECT_NAME = "soundPackList"

#: 没有素材时的空态（必须说清为什么 + 下一步能做什么，不写"已就绪"）
EMPTY_TEXT = "还没有可试听的段落：角色包没提供音效，也可以导入一个音效包（只收 .wav）。"


def build_sound_pack_status(count: int) -> str:
    """状态行的唯一措辞（0 段也不许写成"已就绪"）。"""
    if count <= 0:
        return "动作音效：0 段"
    return f"动作音效：{count} 段（自定义覆盖优先于角色包）"


class SoundPackPanel(QWidget):
    """导入 + 逐段试听。

    构造面刻意分成"目录两个 + 配置一个 + 试听器一个"：目录是素材面（自测可以注入
    临时目录），配置只用来**读**音量，试听器可以换替身。没有任何一处写配置。
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        data_dir: Path | str | None = None,
        asset_dir: Path | str | None = None,
        asset_dir_provider: Callable[[], Path | str | None] | None = None,
        config: Any = None,
        audition: ActionSoundAudition | None = None,
    ) -> None:
        super().__init__(parent)
        self._data_dir = Path(data_dir) if data_dir is not None else None
        self._asset_dir = Path(asset_dir) if asset_dir is not None else None
        self._asset_dir_provider = asset_dir_provider
        self._config = config
        self._audition = audition or ActionSoundAudition(volume=self._volume)
        self._index = action_sound.SoundIndex(entries={})
        self._buttons: dict[str, QPushButton] = {}
        self._last_result: action_sound_pack.ImportResult | None = None
        #: 上一次导入的一句话摘要（挂在提示区，和索引 problems 分开记，互不覆盖）
        self._import_note = ""
        self._build()
        self.refresh()

    # ---------------------------------------------------------------- 装配
    def _build(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)
        self.status_label = QLabel("动作音效：0 段", self)
        self.status_label.setObjectName(STATUS_OBJECT_NAME)
        self.status_label.setWordWrap(True)
        top.addWidget(self.status_label, 1)
        self.import_dir_btn = QPushButton("导入目录…", self)
        self.import_dir_btn.setToolTip("把一个音效包目录装进自定义覆盖层（只收 .wav）")
        self.import_dir_btn.clicked.connect(self.choose_directory)
        self.import_zip_btn = QPushButton("导入 zip…", self)
        self.import_zip_btn.setToolTip("把一个 .zip 音效包装进自定义覆盖层（只收 .wav）")
        self.import_zip_btn.clicked.connect(self.choose_zip)
        self.refresh_btn = QPushButton("刷新", self)
        self.refresh_btn.setToolTip("重扫素材目录（运行时最多 5 秒也会自己发现新文件）")
        self.refresh_btn.clicked.connect(self.refresh)
        for button in (self.import_dir_btn, self.import_zip_btn, self.refresh_btn):
            button.setAutoDefault(False)
            button.setDefault(False)
            top.addWidget(button)
        layout.addLayout(top)

        # 空态/问题行（有素材且没毛病时整行收起，不占地方）
        self.hint_label = QLabel("", self)
        self.hint_label.setObjectName("settingHint")
        self.hint_label.setWordWrap(True)
        self.hint_label.hide()
        layout.addWidget(self.hint_label)

        # 导入结果原文（哪一条拒绝、为什么；没有导入过就收起）
        self.result_label = QLabel("", self)
        self.result_label.setObjectName(RESULT_OBJECT_NAME)
        self.result_label.setWordWrap(True)
        self.result_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.result_label.hide()
        layout.addWidget(self.result_label)

        # 逐段试听列表
        self.list_host = QWidget(self)
        self.list_host.setObjectName(LIST_OBJECT_NAME)
        self._list_layout = QVBoxLayout(self.list_host)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(4)
        layout.addWidget(self.list_host)

    # ---------------------------------------------------------------- 素材面
    def data_dir(self) -> Path | None:
        return self._data_dir

    def asset_dir(self) -> Path | None:
        """角色包素材目录（活动包优先；没有就 None = 只看自定义层）。"""
        if self._asset_dir is not None:
            return self._asset_dir
        if self._asset_dir_provider is not None:
            try:
                resolved = self._asset_dir_provider()
            except Exception:               # noqa: BLE001 - 解析失败 = 只看自定义层
                log.debug("角色包素材目录解析失败（只看自定义覆盖层）", exc_info=True)
                return None
            return Path(resolved) if resolved is not None else None
        return None

    def _volume(self) -> float:
        """试听音量取「动作音效音量」（只读；没有 config 时用出厂值）。"""
        if self._config is None:
            return 0.70
        try:
            return float(self._config.get("action_sound_volume", 0.70))
        except Exception:                   # noqa: BLE001 - 配置面异常按出厂值
            return 0.70

    # ---------------------------------------------------------------- 刷新
    def refresh(self) -> None:
        """重扫索引 + 重建试听行 + 刷新状态/提示（幂等，可反复点）。"""
        asset = self.asset_dir()
        # 没有角色包时给一个必然不存在的目录：``load_sound_index`` 的自定义层照样扫，
        # 用户刚导入的东西不会因为"还没装角色包"而从列表里消失。
        scan_root = asset if asset is not None else Path(self._data_dir or ".") / ".no-pack"
        self._index = action_sound.load_sound_index(scan_root, self._data_dir)
        self._rebuild_rows()
        self.status_label.setText(build_sound_pack_status(len(self._index)))
        self.hint_label.setText(self.hint_text())
        self.hint_label.setVisible(bool(self.hint_label.text()))

    def hint_text(self) -> str:
        """空态 + 问题列表 + 上次导入摘要（每条一行，逐条原文，不合并成一句）。"""
        problems = list(self._index.problems)
        if not len(self._index):
            problems.insert(0, EMPTY_TEXT)
        if self._import_note:
            problems.insert(0, self._import_note)
        return "\n".join(problems)

    def status_text(self) -> str:
        return self.status_label.text()

    def result_text(self) -> str:
        return self.result_label.text()

    def rows(self) -> dict[str, QPushButton]:
        """当前列出的段名 → 播放/停止按钮（顺序即索引顺序）。"""
        return dict(self._buttons)

    def _rebuild_rows(self) -> None:
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._buttons = {}
        for clip in self._index.clips():
            self._buttons[clip] = self._add_row(clip)
        if self._buttons:
            self.list_host.show()
        else:
            self.list_host.hide()

    def _add_row(self, clip: str) -> QPushButton:
        row = QWidget(self.list_host)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        name = QLabel(clip, row)
        name.setWordWrap(True)
        layout.addWidget(name, 1)
        button = QPushButton("播放", row)
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setFixedWidth(72)
        button.setAccessibleName(f"试听「{clip}」")
        button.clicked.connect(lambda _=False, c=clip: self._on_row_clicked(c))
        layout.addWidget(button)
        self._list_layout.addWidget(row)
        return button

    # ---------------------------------------------------------------- 试听
    def playing(self) -> str | None:
        return self._audition.current

    def play(self, clip: str) -> AuditionOutcome:
        """试听一段（走唯一播放出口；不写配置、不碰动作音效的节流账）。"""
        path = self._index.path_for(clip)
        outcome = self._audition.play(clip, path)
        self._sync_buttons()
        if not outcome.played:
            self.hint_label.setText(
                "\n".join([self.hint_text(), f"「{clip}」没有播出来（{outcome.reason}）"]).strip())
            self.hint_label.show()
        return outcome

    def stop(self) -> bool:
        ok = self._audition.stop()
        self._sync_buttons()
        return ok

    def _on_row_clicked(self, clip: str) -> None:
        if self.playing() == clip:
            self.stop()
            return
        self.play(clip)

    def _sync_buttons(self) -> None:
        current = self.playing()
        for clip, button in self._buttons.items():
            button.setText("停止" if clip == current else "播放")

    # ---------------------------------------------------------------- 导入
    def import_from(self, source: Path | str) -> action_sound_pack.ImportResult:
        """无对话框的导入入口（按钮与用例都走这里）。

        导入后**立刻**重扫：用户刚装的东西必须马上在列表里看见，而不是等 5 秒保鲜
        期（面板是"我刚做了什么"的现场，不是运行时那条热加载路径）。
        """
        result = action_sound_pack.import_sound_pack(source, self._data_dir or ".")
        self._last_result = result
        self._import_note = (
            f"本次导入：{len(result.imported)} 段已装"
            f"（替换 {len(result.replaced)}），{len(result.rejected)} 条不合格"
            "（明细见上方）")
        self.result_label.setText(result.report())
        self.result_label.show()
        self.refresh()
        return result

    def last_result(self) -> action_sound_pack.ImportResult | None:
        return self._last_result

    def choose_directory(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "选择一个音效包目录")
        if chosen:
            self.import_from(chosen)

    def choose_zip(self) -> None:
        chosen, _filter = QFileDialog.getOpenFileName(
            self, "选择一个音效包（zip）", "", "音效包 (*.zip)")
        if chosen:
            self.import_from(chosen)


def build_sound_pack_panel(
    host,
    *,
    data_dir: Path | str | None = None,
    asset_dir: Path | str | None = None,
) -> SoundPackPanel:
    """装配面板（骨架只调这一处）：目录取对话框自己那份配置目录，角色包靠现问。"""
    base = data_dir if data_dir is not None else getattr(host.config, "dir", None)
    return SoundPackPanel(
        host,
        data_dir=base,
        asset_dir=asset_dir,
        asset_dir_provider=_default_asset_dir,
        config=host.config,
    )


def _default_asset_dir() -> Path | None:
    """角色包素材目录：活动包优先，没有活动包就取列表里第一套（与「角色与素材」
    页的「动作音效：N 段」同一个判据，见 ``character_packs_page.sound_target_dir``）。"""
    from ..character_packs_page import sound_target_dir

    return sound_target_dir()
