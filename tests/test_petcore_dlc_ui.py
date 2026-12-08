"""``资源与 DLC`` 设置页、徽标角标、引导页入口与窄窗布局测试。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import hashlib
import json
import time
import zipfile
from pathlib import Path

import pytest

from petcore.dlc import installers, model as dlc_model, state as dlc_state
from petcore.dlc.llm_service import LlmStatus, LocalLlmService
from petcore.net.dlc import DlcIndexResult
from petcore.ui.settings.dialog import SettingsDialog
from petcore.ui.settings.page_api import ApiSettingsPage
from petcore.ui.settings.page_dlc import DlcPage
from petcore.ui.settings.page_extensions import ExtensionsPage
from tests.test_petcore_settings import _host


@pytest.fixture(scope="module")
def app():
    from PySide6.QtWidgets import QApplication

    instance = QApplication.instance()
    if instance is None:
        instance = QApplication([])
    return instance


def _sample_zip(path: Path, content: bytes = b"hello") -> tuple[str, int]:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", content)
    raw = path.read_bytes()
    return hashlib.sha256(raw).hexdigest(), len(raw)


def test_dlc_page_refresh_filter_install_mark_seen_and_badge(app, tmp_path: Path) -> None:
    root = tmp_path / "root"
    pkg_dir = tmp_path / "packages"
    pkg_dir.mkdir()
    pkg_path = pkg_dir / "demo-1.0.0.zip"
    sha, size = _sample_zip(pkg_path)

    payload = {
        "schema": 1,
        "items": [
            {
                "id": "demo-game",
                "kind": "standalone_dlc",
                "name": "演示小游戏",
                "version": "1.0.0",
                "filename": "demo-1.0.0.zip",
                "size": size,
                "sha256": sha,
                "urls": ["https://github.com/MerZlin/Animations/releases/download/v1/demo-1.0.0.zip"],
                "summary": "好玩的小游戏",
            },
            {
                "id": "llama-rt",
                "kind": "local_llm_runtime",
                "name": "llama.cpp 运行时",
                "version": "b12397",
                "filename": "rt.zip",
                "size": size,
                "sha256": sha,
                "urls": ["https://github.com/ggml-org/llama.cpp/releases/download/b12397/rt.zip"],
            },
        ],
    }
    index = dlc_model.parse_dlc_index(payload)
    badged: list[int] = []

    host = _host(root)
    host.refresh_dlc_badge_from_index = lambda idx: badged.append(len(idx.items)) or 0
    host.dlc_fetcher = lambda *_a, **_k: DlcIndexResult(
        index=index, origin="https://github.com/MerZlin/Animations/dlc-index.json", fetched_at=time.time()
    )
    host.dlc_downloader = lambda item, dest, **_k: pkg_path

    page = DlcPage(host)
    try:
        page.refresh(blocking=True, force=True)
        assert page.dlc_list.count() == 2
        assert badged == [2]
        # 浏览后 seen_ids 已落盘，第二次算徽标新上架数降为 0
        seen = dlc_state.load_state(root).seen_set()
        assert {"demo-game", "llama-rt"}.issubset(seen)
        assert dlc_model.count_badge(index, {}, seen, platform="win32") == (0, 0)

        # 搜索与分类筛选
        page.select_item("demo-game")
        assert "演示小游戏" in page.detail_label.text()
        page.install_selected(blocking=True)
        assert "demo-game" in dlc_state.load_state(root).installed
        assert page.uninstall_button.isEnabled() is True

        # 分类过滤
        idx_cat = page.category_combo.findData("local_llm")
        page.category_combo.setCurrentIndex(idx_cat)
        assert page.dlc_list.count() == 1
        assert "llama.cpp" in page.dlc_list.item(0).text()
    finally:
        page.dispose()
        page.deleteLater()


def test_dlc_page_not_falsely_dirty_when_managed_runtime_present(app, tmp_path: Path) -> None:
    root = tmp_path / "root"
    rt_dir = root / "dlc" / "llama-rt"
    rt_dir.mkdir(parents=True)
    (rt_dir / "llama-server.exe").write_bytes(b"exe")
    dlc_state.record_installed(
        root,
        item_id="llama-rt",
        kind=dlc_model.KIND_LOCAL_LLM_RUNTIME,
        version="b12397",
        install_dir=str(rt_dir),
        meta={"binary": "llama-server.exe"},
    )
    host = _host(root)
    page = DlcPage(host)
    try:
        assert page.dirty() is False
        assert page.runtime_label.text() == ""
        assert "已自动检测到受管运行时" in page.runtime_label.placeholderText()
        page.discard_changes()
        assert page.dirty() is False
    finally:
        page.dispose()
        page.deleteLater()


def test_llm_status_signal_updates_label_without_scheduler(app, tmp_path: Path) -> None:
    root = tmp_path / "root"
    host = _host(root)
    assert not hasattr(host, "scheduler")
    svc = LocalLlmService(root, config=host.config)
    page = DlcPage(host, llm_service=svc)
    try:
        page._on_llm_status_signal(
            LlmStatus(state="running", port=9931, model_name="Gemma4", alias="gemma-4")
        )
        app.processEvents()
        assert "9931" in page.llm_status_label.text()
    finally:
        page.dispose()
        page.deleteLater()


def test_settings_dialog_badge_api_shortcut_and_narrow_720px(app, tmp_path: Path) -> None:
    root = tmp_path / "root"
    host = _host(root)
    host.dlc_badge_count = 3
    dialog = SettingsDialog(host)
    try:
        dialog.resize(720, 520)
        dialog.show()
        app.processEvents()

        # 侧栏角标显示 (3) 但 select_page("dlc") 仍命中
        dlc_nav = [
            dialog.nav.item(i).text()
            for i in range(dialog.nav.count())
            if dialog.nav.item(i).text().startswith("资源与 DLC")
        ]
        assert dlc_nav == ["资源与 DLC (3)"]
        dialog.set_dlc_badge(0)
        assert dialog.select_page("dlc") is True

        # 扩展管理默认隐藏插件市场
        ext = dialog.page_for_key("mods")
        assert isinstance(ext, ExtensionsPage)
        assert [ext.nav.item(i).text() for i in range(ext.nav.count())] != []
        assert not any("插件市场" in ext.nav.item(i).text() for i in range(ext.nav.count()))

        # API 页「本地模型指南」一键跳转到 dlc#本地模型
        api_page = dialog.page_for_key("api")
        assert isinstance(api_page, ApiSettingsPage)
        api_page.open_local_llm_dlc_button.click()
        app.processEvents()
        assert dialog.stack.currentWidget() is dialog.page_for_key("dlc")

        # 720px 窄窗不水平溢出
        dlc_page = dialog.page_for_key("dlc")
        assert dlc_page.local_model_combo.minimumWidth() <= dlc_page.scroll.viewport().width() - 40
        assert dlc_page.scroll.horizontalScrollBar().maximum() == 0
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()


def test_download_panel_supports_over_2gib_percentage_and_multi_file_speed(app) -> None:
    from petcore.ui.download_progress import DownloadPanel

    panel = DownloadPanel(with_cancel=True)
    try:
        total_3g = 3 * 1024 * 1024 * 1024
        done_1_5g = total_3g // 2
        panel.begin(total_3g, connections=4)
        panel.update_progress(done_1_5g, total_3g)
        assert panel.progress_bar.maximum() == 1000
        assert panel.progress_bar.value() == 500
        assert "50.0%" in panel.progress_label.text()
        assert "1.5 GiB / 3.0 GiB" in panel.progress_label.text()

        panel.update_multi_progress(3, 8, 2 * 1024 * 1024, item_fraction=0.5, label="走路.webp")
        assert panel.progress_bar.value() == 438
        assert "43.8%" in panel.progress_label.text()
        assert "第 4/8 个" in panel.progress_label.text()
        assert "2.0 MiB" in panel.progress_label.text()

        panel.set_installing("正在校验并安装到 D:/DLC/character.gpt…")
        assert panel.progress_bar.maximum() == 0
        assert not panel.cancel_button.isEnabled()
    finally:
        panel.deleteLater()


def test_dlc_install_location_dialog_and_dlc_install_dir_setting(app, tmp_path: Path) -> None:
    from petcore.ui.settings.dlc_install_dialog import DlcInstallLocationDialog

    root = tmp_path / "root"
    custom = tmp_path / "ChosenDlcRoot"
    custom.mkdir()
    dlg = DlcInstallLocationDialog(
        item_name="GPT 动作包",
        kind_label="aboutme 角色包",
        default_dir=custom,
        subdir="character.gpt",
        size_bytes=1024 * 1024,
        show_activate_option=True,
        default_activate=True,
    )
    try:
        assert dlg.path_edit.text() == str(custom)
        assert str(custom / "character.gpt") in dlg.preview_label.text()
        assert dlg.remember_check.isChecked() is False
        assert dlg.activate_check.isChecked() is True
        dlg.show()
        app.processEvents()
        dlg.remember_check.setChecked(True)
        dlg.done(dlg.DialogCode.Accepted)
        choice = dlg.choice()
        assert choice.accepted is True
        assert choice.base_dir == custom
        assert choice.remember_default is True
        assert choice.activate_after_install is True

        # 720px 下 3 个受影响设置页均零横向溢出
        dialog = SettingsDialog(host := _host(root))
        try:
            dialog.resize(720, 520)
            dialog.show()
            app.processEvents()
            for key in ("dlc", "mods", "pets"):
                assert dialog.select_page(key) is True
                app.processEvents()
                p = dialog.page_for_key(key)
                if key == "mods":
                    p = p._entries["mods"][1]
                assert p.scroll.horizontalScrollBar().maximum() == 0, f"{key} 720px overflow"
        finally:
            dialog.close()
            dialog.deleteLater()
            app.processEvents()

        # 不足磁盘空间保护（请求超过可用空间必然拦截）
        huge = DlcInstallLocationDialog(
            item_name="超大包",
            kind_label="本地模型",
            default_dir=custom,
            subdir="huge",
            size_bytes=100 * 1024**4,
        )
        try:
            assert not huge.confirm_button.isEnabled()
            assert "磁盘空间不足" in huge.preview_label.text()
        finally:
            huge.deleteLater()
    finally:
        dlg.deleteLater()

    # dlc_install_dir 在设置页中的 dirty / save / discard 语义
    host = _host(root)
    page = DlcPage(host)
    try:
        assert page.dirty() is False
        page.dlc_install_dir_edit.setText(str(custom))
        assert page.dirty() is True
        page.confirm_save()
        assert host.config.get("dlc_install_dir") == str(custom)
        assert page.dirty() is False
        page.dlc_install_dir_edit.setText(str(tmp_path / "other"))
        page.discard_changes()
        assert page.dlc_install_dir_edit.text() == str(custom)
    finally:
        page.dispose()
        page.deleteLater()


def test_dlc_page_aboutme_one_stop_install_and_no_rollback_on_cancel(
    app, tmp_path: Path, monkeypatch
) -> None:
    from petcore.mods import url_install
    from petcore.ui.settings.dlc_install_dialog import DlcInstallChoice

    root = tmp_path / "root"
    custom_base = tmp_path / "CustomMods"
    custom_base.mkdir()

    # 准备本地伪造 fetch_tree 产物
    fake_tree = tmp_path / "fake-gpt-tree"
    (fake_tree / "spritesheet").mkdir(parents=True)
    (fake_tree / "spritesheet" / "待机.webp").write_bytes(b"RIFFxxxxWEBP")
    (fake_tree / "manifest.json").write_text(
        json.dumps(
            {
                "id": "gpt1-pet",
                "name": "gpt1",
                "canvasWidth": 64,
                "canvasHeight": 64,
                "idleAnimationId": "a1",
                "animations": [
                    {
                        "id": "a1",
                        "name": "待机",
                        "sources": {"webp": "spritesheet/待机.webp"},
                        "spritesheet": {
                            "frameWidth": 32,
                            "frameHeight": 32,
                            "columns": 2,
                            "rows": 2,
                            "frameCount": 4,
                            "fps": 12,
                        },
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (fake_tree / "actions.json").write_text("{}", encoding="utf-8")

    monkeypatch.setattr(
        url_install,
        "fetch_tree",
        lambda url, **_k: (
            fake_tree,
            url_install.PackagePreview(
                kind="sprite",
                package_id="character.gpt",
                name="GPT 动作包",
                version="1.0.0",
                mod_kind="content",
                source=url,
            ),
        ),
    )
    monkeypatch.setattr(url_install, "discard", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "petcore.ui.settings.page_dlc.prompt_dlc_install_location",
        lambda *_a, **_k: DlcInstallChoice(
            accepted=True,
            base_dir=custom_base,
            remember_default=True,
            activate_after_install=True,
        ),
    )

    host = _host(root)
    activated: list[str] = []

    def _activate(char_id: str) -> bool:
        activated.append(char_id)
        host.config.set("character", char_id)
        dialog.commit_external_key("character", char_id)
        return True

    host.activate_installed_character = _activate
    dialog = SettingsDialog(host)
    try:
        dialog.resize(720, 520)
        dlc_page = dialog.page_for_key("dlc")
        assert isinstance(dlc_page, DlcPage)
        idx = dlc_page.aboutme_combo.findData("gpt")
        assert idx >= 0
        dlc_page.aboutme_combo.setCurrentIndex(idx)
        dlc_page.start_aboutme_install()

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            app.processEvents()
            if activated:
                break
            time.sleep(0.02)

        assert activated == ["gpt"]
        assert (custom_base / "character.gpt" / "mod.json").is_file()
        assert dlc_page.dlc_install_dir_edit.text() == str(custom_base)
        assert str(custom_base / "character.gpt") in dlc_page.aboutme_status.text()

        # 点取消不回滚已经切换的新角色和已记住的默认安装目录
        dialog.reject()
        assert host.config.get("character") == "gpt"
        assert host.config.get("dlc_install_dir") == str(custom_base)
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()
