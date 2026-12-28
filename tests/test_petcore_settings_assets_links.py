"""「常规 → 数据」里的在线素材包与 DLC 收敛行、存储位置行，以及 PackRow 向后兼容回归。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from pathlib import Path

import pytest
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QLabel, QPushButton

from petcore.ui import external_links
from petcore.ui.settings.base import SettingsCard, page_search_texts
from petcore.ui.settings.pack_download import PackRow, PackTarget
from tests.test_petcore_settings import _host

CONVERGED_ROW = "在线素材包与 DLC"


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication

    instance = QApplication.instance()
    if instance is None:
        instance = QApplication([])
    return instance


def _general_page(app, tmp_path: Path):
    from petcore.ui.settings.pages_core import GeneralPage

    return GeneralPage(_host(tmp_path))


def _data_card(page) -> SettingsCard:
    title = next(
        label
        for label in page.findChildren(QLabel)
        if label.objectName() == "sectionTitle" and label.text().strip() == "数据"
    )
    card = title.parentWidget().findChild(SettingsCard)
    assert card is not None
    return card


def _row_buttons(page, title: str) -> list[QPushButton]:
    """按行标题找到该行容器里的按钮（``add_row`` 的行 = 标题 → 文字块 → 行）。"""
    label = next(
        label
        for label in page.findChildren(QLabel)
        if label.objectName() == "settingLabel" and label.text().strip() == title
    )
    row = label.parentWidget().parentWidget()
    return list(row.findChildren(QPushButton))


def _button(buttons: list[QPushButton], text: str) -> QPushButton:
    matches = [button for button in buttons if button.text().strip() == text]
    assert len(matches) == 1, [button.text() for button in buttons]
    return matches[0]


def test_converged_pack_row_sits_in_the_data_card(app, tmp_path: Path) -> None:
    page = _general_page(app, tmp_path)
    try:
        titles = [
            label.text().strip()
            for label in _data_card(page).findChildren(QLabel)
            if label.objectName() == "settingLabel"
        ]
        assert "角色资源包" in titles
        assert "数据目录" in titles
        assert "缓存目录" in titles
        assert CONVERGED_ROW in titles, titles
        assert "完整角色素材包" not in titles
        assert "高清完整角色素材包" not in titles
        assert titles.index("角色资源包") < titles.index(CONVERGED_ROW)
    finally:
        page.deleteLater()


def test_converged_pack_row_has_dlc_and_external_links(app, tmp_path: Path) -> None:
    page = _general_page(app, tmp_path)
    try:
        buttons = _row_buttons(page, CONVERGED_ROW)
        texts = [button.text().strip() for button in buttons]
        assert texts == ["前往「资源与 DLC」", "打开 GitHub", "夸克网盘"], texts
        assert min(button.minimumWidth() for button in buttons) < 60
    finally:
        page.deleteLater()


def test_pack_row_texts_are_searchable(app, tmp_path: Path) -> None:
    page = _general_page(app, tmp_path)
    try:
        haystack = " ".join(page_search_texts(page))
        for needle in ("在线素材包与 DLC", "前往「资源与 DLC」", "夸克网盘", "GitHub", "缓存目录", "清空缓存"):
            assert needle in haystack, needle
        assert "导入角色目录" in haystack
    finally:
        page.deleteLater()


def test_dlc_shortcut_jumps_to_dlc_page(app, tmp_path: Path, monkeypatch) -> None:
    """点「前往「资源与 DLC」」打开或切换到 DLC 页，不打开浏览器且不脏草稿。"""
    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    host = _host(tmp_path)
    jumped: list[str] = []
    host.navigate_settings = lambda key: jumped.append(key) or True
    from petcore.ui.settings.pages_core import GeneralPage

    page = GeneralPage(host)
    try:
        _button(_row_buttons(page, CONVERGED_ROW), "前往「资源与 DLC」").click()
        assert opened == []
        assert jumped == ["dlc"]
        assert page.dirty() is False
    finally:
        page.deleteLater()


def test_download_button_on_pack_row_stays_in_app(app, tmp_path: Path, monkeypatch) -> None:
    """旧 PackRow 组件自身仍可在应用内启动下载并显示进度区。"""
    from petcore.ui.settings import pack_download

    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    started: list[object] = []

    def _fake_start(self) -> None:
        started.append(self)

    monkeypatch.setattr(pack_download.PackJob, "start", _fake_start)
    page = _general_page(app, tmp_path)
    try:
        row = PackRow(
            page,
            target=PackTarget(
                pack_id="shenshen",
                index_url=external_links.PACK_INDEX_URL,
                index_fallbacks=external_links.PACK_INDEX_FALLBACKS,
                links={"github": external_links.CHARACTER_PACKS_URL, "quark": external_links.QUARK_URL},
            ),
            parent=page,
        )
        row.download_button.click()
        assert opened == []
        assert started, "下载任务没有启动"
        assert row.panel.isHidden() is False
        assert row.download_button.isEnabled() is False
        row.cancel_download()
        assert row.download_button.isEnabled() is True
    finally:
        row.dispose()
        page.deleteLater()


def test_pack_links_open_the_verified_urls(app, tmp_path: Path, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    page = _general_page(app, tmp_path)
    try:
        buttons = _row_buttons(page, CONVERGED_ROW)
        _button(buttons, "打开 GitHub").click()
        _button(buttons, "夸克网盘").click()
        assert opened == [
            external_links.CHARACTER_PACKS_URL,
            external_links.QUARK_URL,
        ]
    finally:
        page.deleteLater()


def test_pack_links_leave_no_draft_behind(app, tmp_path: Path, monkeypatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        QDesktopServices,
        "openUrl",
        lambda url: opened.append(url.toString()) or True,
    )
    page = _general_page(app, tmp_path)
    try:
        assert page.dirty() is False
        buttons = _row_buttons(page, CONVERGED_ROW)
        _button(buttons, "打开 GitHub").click()
        _button(buttons, "夸克网盘").click()
        assert len(opened) == 2
        assert page.dirty() is False
    finally:
        page.deleteLater()


def test_index_url_points_at_the_animations_repo() -> None:
    assert external_links.PACK_INDEX_URL.startswith("https://")
    assert "MerZlin/dsh-pet-mod" in external_links.PACK_INDEX_URL
    assert external_links.PACK_INDEX_URL.endswith("packs-index.json")
    # 主源是 Release 资产（走 api 直链，永远最新），raw 只做兜底。
    assert "/releases/download/" in external_links.PACK_INDEX_URL
    assert external_links.PACK_INDEX_URL.endswith("packs-index.json")
    assert external_links.PACK_INDEX_FALLBACKS
    assert all(url.startswith("https://") for url in external_links.PACK_INDEX_FALLBACKS)
    assert any("jsdelivr" in url for url in external_links.PACK_INDEX_FALLBACKS)
    assert any("raw.githubusercontent.com" in url for url in external_links.PACK_INDEX_FALLBACKS)


def _fake_download(path: Path):
    from types import SimpleNamespace

    return SimpleNamespace(path=path, from_cache=True, connections=1)


def test_import_uses_the_index_character_id_not_the_zip_name(app, tmp_path: Path) -> None:
    """`shenshen-1.zip` 不能装成 `character.shenshen-1`：角色 id 取索引里的 character。"""
    from types import SimpleNamespace

    from petcore.ui.settings.pack_download import PackJob

    page = _general_page(app, tmp_path)
    try:
        row = PackRow(
            page,
            target=PackTarget(
                pack_id="shenshen",
                index_url=external_links.PACK_INDEX_URL,
                index_fallbacks=external_links.PACK_INDEX_FALLBACKS,
                links={"github": external_links.CHARACTER_PACKS_URL, "quark": external_links.QUARK_URL},
            ),
            parent=page,
        )
        archive = tmp_path / "shenshen-1.zip"
        archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        job = PackJob(
            target=row._target, dest_dir=tmp_path, cache_file=tmp_path / "index.json"
        )
        job.entry = SimpleNamespace(character="shenshen")
        row._job = job
        row._on_done(_fake_download(archive))
        assert row.character_id() == "shenshen"
        assert row.import_button.isHidden() is False
    finally:
        row.dispose()
        page.dispose()
        page.deleteLater()


def test_import_falls_back_to_the_pack_id_without_an_index_entry(app, tmp_path: Path) -> None:
    page = _general_page(app, tmp_path)
    try:
        row = PackRow(
            page,
            target=PackTarget(
                pack_id="shenshen",
                index_url=external_links.PACK_INDEX_URL,
                index_fallbacks=external_links.PACK_INDEX_FALLBACKS,
                links={"github": external_links.CHARACTER_PACKS_URL, "quark": external_links.QUARK_URL},
            ),
            parent=page,
        )
        archive = tmp_path / "shenshen-1.zip"
        archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        row._job = None
        row._on_done(_fake_download(archive))
        assert row.character_id() == "shenshen"
    finally:
        row.dispose()
        page.dispose()
        page.deleteLater()


def test_index_loader_falls_back_to_the_second_source(tmp_path, monkeypatch):
    """主索引源挂了要走兜底，且成功的那份要落缓存。"""
    import json

    from petcore.ui.settings import pack_download

    calls: list[str] = []

    def fake_fetch(url, timeout=15.0):
        calls.append(url)
        if "releases/download" in url:
            raise ConnectionError("blocked")
        return json.dumps(
            {
                "schema": 1,
                "packs": [
                    {
                        "id": "blue-fish",
                        "name": "蓝胖鱼",
                        "version": "1",
                        "filename": "blue-fish.zip",
                        "size": 10,
                        "sha256": "a" * 64,
                        "character": "blue_fish",
                        "urls": ["https://github.com/x/y/releases/download/v1/blue-fish.zip"],
                    }
                ],
            }
        ).encode()

    monkeypatch.setattr(pack_download, "fetch_index_payload", fake_fetch)
    cache = tmp_path / "index.json"
    index = pack_download.fetch_first_index(
        (
            "https://github.com/a/b/releases/download/v1/i.json",
            "https://raw.githubusercontent.com/a/b/i.json",
        ),
        cache,
    )
    assert [p.id for p in index.packs] == ["blue-fish"]
    # 主源连续失败（含重试）后落到第二条；顺序必须是主源在前。
    assert calls[0] == calls[1] and "releases/download" in calls[0], calls
    assert calls[-1].startswith("https://raw.githubusercontent.com"), calls
    assert cache.is_file(), "成功的索引要落盘，下次不用再联网"


def test_index_loader_reports_every_source(tmp_path, monkeypatch):
    import pytest as _pytest

    from petcore.ui.settings import pack_download

    def boom(url, timeout=15.0):
        raise ConnectionError("nope")

    monkeypatch.setattr(pack_download, "fetch_index_payload", boom)
    with _pytest.raises(ValueError) as caught:
        pack_download.fetch_first_index(
            (
                "https://github.com/a/b/releases/download/v1/i.json",
                "https://raw.githubusercontent.com/a/b/i.json",
            ),
            tmp_path / "index.json",
        )
    message = str(caught.value)
    assert "github.com" in message and "raw.githubusercontent.com" in message


_GOOD_INDEX = {
    "schema": 1,
    "packs": [
        {
            "id": "blue-fish",
            "name": "蓝胖鱼",
            "version": "1",
            "filename": "blue-fish.zip",
            "size": 10,
            "sha256": "a" * 64,
            "character": "blue_fish",
            "urls": ["https://github.com/x/y/releases/download/v1/blue-fish.zip"],
        }
    ],
}

_STALE_INDEX = {
    "schema": 1,
    "packs": [
        {
            **_GOOD_INDEX["packs"][0],
            "parts": [{"filename": "p.zip.001", "size": 10, "sha256": "b" * 64, "urls": []}],
        }
    ],
}


def test_stale_payload_from_one_source_falls_through(tmp_path, monkeypatch):
    """旧索引（分片 urls 为空）只该跳过那个源，不许终止链路、更不许写进缓存。"""
    import json

    from petcore.ui.settings import pack_download

    seen: list[str] = []

    def fake_fetch(url, timeout=15.0):
        seen.append(url)
        if "github.com" in url:  # 主源返回旧索引（现场就是这样）
            return json.dumps(_STALE_INDEX).encode()
        return json.dumps(_GOOD_INDEX).encode()

    monkeypatch.setattr(pack_download, "fetch_index_payload", fake_fetch)
    cache = tmp_path / "index.json"
    index = pack_download.fetch_first_index(
        ("https://github.com/a/b/releases/download/v1/i.json",
         "https://fastly.jsdelivr.net/gh/a/b@main/i.json"),
        cache,
    )
    assert [p.id for p in index.packs] == ["blue-fish"]
    # 缓存里必须是那份能用的索引，不是旧内容。
    assert '"parts"' not in cache.read_text(encoding="utf-8"), "坏内容不许落缓存"
    # 主源自带重试（同一地址两次），然后才轮到兜底源。
    assert seen[0] == seen[1] and "fastly.jsdelivr.net" in seen[-1], seen


def test_stale_only_caches_report_every_source(tmp_path, monkeypatch):
    import json

    import pytest as _pytest

    from petcore.ui.settings import pack_download

    monkeypatch.setattr(
        pack_download, "fetch_index_payload", lambda url, timeout=15.0: json.dumps(_STALE_INDEX).encode()
    )
    cache = tmp_path / "index.json"
    with _pytest.raises(ValueError) as caught:
        pack_download.fetch_first_index(("https://fastly.jsdelivr.net/gh/a/b@main/i.json",), cache)
    assert "fastly.jsdelivr.net" in str(caught.value)
    assert not cache.exists(), "全失败也不许留下缓存"


def test_broken_cache_is_deleted(tmp_path):
    from petcore.ui.settings import pack_download

    cache = tmp_path / "index.json"
    cache.write_text("{not json", encoding="utf-8")
    assert pack_download.load_cached_index(cache) is None
    assert not cache.exists(), "解析不了就删掉，别把用户卡到 TTL 结束"


def test_valid_cache_is_reused(tmp_path, monkeypatch):
    import json

    from petcore.ui.settings import pack_download

    cache = tmp_path / "index.json"
    cache.write_text(json.dumps(_GOOD_INDEX), encoding="utf-8")

    def boom(*_a, **_k):
        raise AssertionError("有效缓存不该再联网")

    monkeypatch.setattr(pack_download, "fetch_index_payload", boom)
    index = pack_download.fetch_first_index(
        ("https://example.invalid/i.json",), cache, use_cache=True
    )
    assert [p.id for p in index.packs] == ["blue-fish"]


def test_legacy_cache_with_empty_part_urls_is_dropped(tmp_path):
    """现场就是这个：旧索引写进了缓存，之后每次都报「分片 1 urls 为空」。"""
    import json

    from petcore.ui.settings import pack_download

    cache = tmp_path / "index.json"
    cache.write_text(json.dumps(_STALE_INDEX), encoding="utf-8")
    assert pack_download.load_cached_index(cache) is None
    assert not cache.exists()


def test_mirror_policy_row_writes_and_rolls_back(app, tmp_path: Path) -> None:
    from petcore.net.github_mirrors import ALL_MIRROR_POLICIES

    page = _general_page(app, tmp_path)
    try:
        combo = page.mirror_combo
        assert [combo.itemData(i) for i in range(combo.count())] == list(ALL_MIRROR_POLICIES)
        assert combo.currentData() == "auto"
        assert page.dirty() is False
        combo.setCurrentIndex(combo.findData("gh-proxy"))
        assert page.config().get("pack_mirror_policy") == "gh-proxy", "切换即时生效"
        assert page.dirty() is True
        page.discard_changes()
        assert page.config().get("pack_mirror_policy") == "auto", "取消要回滚"
        assert combo.currentData() == "auto"
        assert page.dirty() is False
    finally:
        page.dispose()
        page.deleteLater()


def test_custom_mirror_prefix_row_enable_validate_save_and_rollback(app, tmp_path: Path) -> None:
    page = _general_page(app, tmp_path)
    try:
        combo = page.mirror_combo
        edit = page.custom_mirror_edit
        assert edit.isEnabled() is False
        assert page.dirty() is False

        combo.setCurrentIndex(combo.findData("gh-proxy"))
        assert edit.isEnabled() is False
        assert page.dirty() is True

        combo.setCurrentIndex(combo.findData("custom"))
        assert edit.isEnabled() is True

        edit.setText("http://insecure.example")
        assert page.config().get("pack_mirror_custom_url") == ""
        assert page.custom_mirror_hint.isHidden() is False

        edit.setText("https://mirror.example.com/gh")
        assert page.config().get("pack_mirror_custom_url") == "https://mirror.example.com/gh/"
        assert page.custom_mirror_hint.isHidden() is True
        assert page.dirty() is True

        combo.setCurrentIndex(combo.findData("mirror"))
        assert edit.isEnabled() is False
        assert edit.text() == "https://mirror.example.com/gh", "切走策略时保留已填前缀"

        page.discard_changes()
        assert page.config().get("pack_mirror_policy") == "auto"
        assert page.config().get("pack_mirror_custom_url") == ""
        assert edit.text() == ""
        assert edit.isEnabled() is False
        assert page.dirty() is False

        combo.setCurrentIndex(combo.findData("custom"))
        edit.setText("https://mirror.example.com/gh")
        page.draft()
        page.confirm_save()
        assert page.dirty() is False
        assert edit.text() == "https://mirror.example.com/gh/"
        assert page.config().get("pack_mirror_custom_url") == "https://mirror.example.com/gh/"
    finally:
        page.dispose()
        page.deleteLater()


def test_mirror_policy_row_is_searchable(app, tmp_path: Path) -> None:
    page = _general_page(app, tmp_path)
    try:
        haystack = " ".join(page_search_texts(page))
        for needle in ("下载镜像", "jsDelivr", "镜像", "gh-proxy", "ghfast", "公益镜像", "自定义镜像"):
            assert needle in haystack, needle
        assert "下载镜像" in " ".join(page.keywords())
        assert "gh-proxy" in " ".join(page.keywords())
    finally:
        page.dispose()
        page.deleteLater()


def test_general_page_mirror_rows_fit_compact_720px_dialog(app, tmp_path: Path) -> None:
    from petcore.ui.settings.dialog import SettingsDialog

    dialog = SettingsDialog(_host(tmp_path))
    try:
        dialog.resize(720, 560)
        dialog.show()
        app.processEvents()
        page = dialog.page_for_key("general")
        assert page is not None
        viewport_w = page.scroll.viewport().width()
        # 下载镜像下拉框与自定义输入框自身宽度必须放得进 720px 窄窗内容区（含卡片边距）。
        assert page.mirror_combo.minimumWidth() <= viewport_w - 90
        assert page.custom_mirror_edit.minimumSizeHint().width() <= viewport_w - 90
        assert page.mirror_combo.isVisible() and page.mirror_combo.height() >= 26
        assert page.custom_mirror_edit.isVisible() and page.custom_mirror_edit.height() >= 26
        assert page.mirror_combo.width() <= page.content.width()
        assert page.custom_mirror_edit.width() <= page.content.width()
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()


def test_fetch_first_index_tries_proxy_and_falls_back_without_caching_bad_payload(
    tmp_path, monkeypatch
):
    import json

    from petcore.ui.settings import pack_download

    seen: list[str] = []

    def fake_fetch(url, timeout=15.0):
        seen.append(url)
        if url.startswith("https://gh-proxy.com/"):
            # 模拟公益站返回被拦截/未信任主机索引，绝不能写进缓存。
            return b"<html>blocked</html>"
        return json.dumps(_GOOD_INDEX).encode()

    monkeypatch.setattr(pack_download, "fetch_index_payload", fake_fetch)
    cache = tmp_path / "index.json"
    index = pack_download.fetch_first_index(
        ("https://github.com/a/b/releases/download/v1/i.json",),
        cache,
        attempts=1,
        policy="gh-proxy",
    )
    assert [p.id for p in index.packs] == ["blue-fish"]
    assert seen == [
        "https://gh-proxy.com/https://github.com/a/b/releases/download/v1/i.json",
        "https://github.com/a/b/releases/download/v1/i.json",
    ]
    assert json.loads(cache.read_text(encoding="utf-8")) == _GOOD_INDEX


def test_cancelled_pack_completion_cannot_replace_retry(app, tmp_path, monkeypatch):
    import threading

    from petcore.ui.settings.pack_download import PackJob

    page = _general_page(app, tmp_path)
    row = PackRow(page, target=PackTarget("fish", "http://127.0.0.1", {}), parent=page)
    monkeypatch.setattr(PackJob, "start", lambda self: None)
    archive = tmp_path / "old.zip"
    archive.write_bytes(b"archive")
    try:
        row.start_download()
        old = row._job
        thread = threading.Thread(target=old.done.emit, args=(_fake_download(archive),))
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
        row.cancel_download()
        row.start_download()
        app.processEvents()
        assert row._job is not old
        assert row.import_button.isHidden()
        assert not row.download_button.isEnabled()
    finally:
        row.dispose()
        page.dispose()
        page.deleteLater()
