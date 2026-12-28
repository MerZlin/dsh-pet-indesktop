"""设置侧栏「致谢」页：作者、贡献者、特别鸣谢、issue/PR 协作者、粉丝、签名与纪念品。

名单面板是 :class:`ThanksPanel`（来自 ``page_about_thanks``）：签名与 B 站凭据
都是保存即生效，所以本页 ``dirty()`` 恒为假，不参与设置窗的保存/取消事务。
"""

from __future__ import annotations

from .base import SettingsPage
from .page_about_thanks import ThanksPanel
from .souvenirs.cabinet import Cabinet


class ThanksPage(SettingsPage):
    title = "致谢"

    def __init__(self, host, parent=None) -> None:
        super().__init__(host, parent)
        with self.tab("credits", "致谢名单") as tab:
            self.panel = ThanksPanel(self.host, tab)
            self._append_section_widget(self.panel)
        with self.tab("souvenirs", "纪念品") as tab:
            self.cabinet = Cabinet(tab, host.config)
            self._append_section_widget(self.cabinet)
            self.add_note("点击检视，拖动旋转。　形象来源  B站 @ZipZipPipe")
        self.tab_container.currentKeyChanged.connect(self._tab_changed)
        self._tab_changed("credits")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # Reserve room for title, tabs, instructions and the settings footer.
        self.cabinet.fit_height(event.size().height())

    def _tab_changed(self, key):
        # The long credits list must not dictate the size of the cabinet.
        self.panel.setVisible(key == "credits")
        self.cabinet.setVisible(key == "souvenirs")
        if key == "credits" and self.isVisible():
            self.panel.refresh_if_stale()

    def dirty(self) -> bool:
        return False

    def dispose(self) -> None:
        self.cabinet.dispose()
        self.panel.dispose()
        super().dispose()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.tab_container.currentKey() == "credits":
            self.panel.refresh_if_stale()

    def keywords(self) -> list[str]:
        return [
            "致谢",
            "鸣谢",
            "感谢",
            "作者",
            "贡献者",
            "特别鸣谢",
            "粉丝",
            "签名",
            "开源",
            "contributors",
            "credits",
            "thanks",
            "fans",
        ]
