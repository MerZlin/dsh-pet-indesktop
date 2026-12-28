"""``资源与 DLC`` 设置页、徽标角标、引导页入口与窄窗布局测试。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt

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
from petcore.ui.settings.page_dlc import (
    DlcPage,
    _DLC_ROLE_BADGE,
    _DLC_ROLE_STATE,
    _DLC_ROLE_TEXT,
    _badge_palette,
)
from petcore.ui.settings.style import DARK, LIGHT
from petcore.ui.settings.page_extensions import ExtensionsPage
from tests import petcore_mod_entries as mod_entries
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
        svc._publish(
            svc._generation,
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


def test_custom_dir_feature_mod_hot_reload_syncs_extensions_and_navigates(
    app, tmp_path: Path, monkeypatch
) -> None:
    """回归：自定义 DLC 目录安装功能扩展后，CoreHost 真正加载、扩展管理实时同步、可直达子页。"""
    import json
    import zipfile

    from petcore.dlc import installers as dlc_installers
    from petcore.mods import loader as mod_loader
    from petcore.mods import state as mods_state
    from petcore.mods.feature import FeatureManager
    from petcore.ui.settings.dlc_install_dialog import DlcInstallChoice
    del dlc_installers

    root = tmp_path / "root"
    custom_dir = tmp_path / "CustomDlc"
    custom_dir.mkdir()

    # 1. 构建一个带设置页与右键菜单贡献的真实 feature_mod ZIP
    mod_zip = tmp_path / "fun.customtravel-2.1.0.zip"
    manifest = {
        "schema": 1,
        "id": "fun.customtravel",
        "kind": "feature",
        "name": "Custom Travel",
        "name_zh": "旅行肥鱼测试",
        "version": "2.1.0",
        "api_version": "1",
        "core_requires": ">=0.1.0,<2.0.0",
        "author": "official",
        "execution": "host-only",
        "entrypoint": mod_entries.PACKAGE_CREATE_HOST,
        "capabilities": ["settings.read"],
    }
    host_code = (
        "from petcore.contracts.contributions import Contribution\n"
        "from petcore.contracts.feature import FeatureDefinition\n"
        "from petcore.ui.settings.base import SettingsPage\n"
        "class _Page(SettingsPage):\n"
        "    title = '旅行青蛙'\n"
        "    def __init__(self, host, parent=None):\n"
        "        super().__init__(host, parent)\n"
        "def create_host(_ctx):\n"
        "    return FeatureDefinition(\n"
        "        owner='fun.customtravel',\n"
        "        contributions=(\n"
        "            Contribution(kind='menu', id='open', data={'label': '旅行手账', 'command': 'open'}),\n"
        "            Contribution(kind='settings_page', id='customtravel', data={'title': '旅行青蛙', 'group': 'addon'}),\n"
        "        ),\n"
        "        settings_factory=lambda host: _Page(host),\n"
        "    )\n"
    )
    with zipfile.ZipFile(mod_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mod.json", json.dumps(manifest, ensure_ascii=False))
        zf.writestr("host/__init__.py", host_code)
    raw_bytes = mod_zip.read_bytes()
    sha = hashlib.sha256(raw_bytes).hexdigest()

    # 2. 预先把该扩展标为曾停用、且全局 allow_feature_mods=False，验证一条龙全部打通
    mods_state.set_enabled(root, "fun.customtravel", False)

    payload = {
        "schema": 1,
        "items": [
            {
                "id": "fun.customtravel",
                "kind": "feature_mod",
                "name": "旅行肥鱼测试",
                "version": "2.1.0",
                "filename": mod_zip.name,
                "size": len(raw_bytes),
                "sha256": sha,
                "urls": [f"https://github.com/MerZlin/dsh-pet-mod/releases/download/v1/{mod_zip.name}"],
                "meta": {"mod_id": "fun.customtravel"},
            }
        ],
    }
    index = dlc_model.parse_dlc_index(payload)

    host = _host(root)
    host.config.set("allow_feature_mods", False)
    host.load_result = mod_loader.load_mods(root, allow_feature_mods=False)
    host.features = FeatureManager(host)
    host.settings_pages = lambda: host.features.settings_pages()
    host.dlc_fetcher = lambda *_a, **_k: DlcIndexResult(
        index=index, origin="https://github.com/MerZlin/dsh-pet-mod/dlc-index.json", fetched_at=time.time()
    )
    host.dlc_downloader = lambda item, dest, **_k: mod_zip

    # 模拟 CoreHost.load_user_mods 的真实自定义目录放行逻辑（app.py 修复点）
    def _reload_mods() -> None:
        host.load_result = mod_loader.load_mods(
            root, allow_feature_mods=bool(host.config.get("allow_feature_mods"))
        )
        host.features = FeatureManager(host)
        registered = dlc_state.registered_feature_mod_paths(root)
        user_roots = tuple(p.resolve() for p in (root / "mods",))
        for mod in host.load_result.mods:
            if mod.kind != "feature" or not mod.enabled:
                continue
            mod_path = mod.path.resolve()
            if not (
                any(mod_path == b or b in mod_path.parents for b in user_roots)
                or mod_path in registered
            ):
                continue
            host.features.load(
                pack=mod.path,
                owner=mod.id,
                entrypoint=mod.manifest.entrypoint,
                config={},
            )
        ext = dialog.page_for_key("mods")
        if ext is not None and hasattr(ext, "sync_contributions"):
            ext.sync_contributions()

    host.reload_mods = _reload_mods
    monkeypatch.setattr(
        "petcore.ui.settings.page_dlc.prompt_dlc_install_location",
        lambda *_a, **_k: DlcInstallChoice(
            accepted=True,
            base_dir=custom_dir,
            remember_default=False,
            activate_after_install=True,
        ),
    )

    dialog = SettingsDialog(host)
    try:
        dlc_page = dialog.page_for_key("dlc")
        ext_page = dialog.page_for_key("mods")
        assert isinstance(dlc_page, DlcPage)
        assert ext_page is not None
        assert not ext_page.has_tab("extension:customtravel")

        dlc_page.refresh(blocking=True, force=True)
        dlc_page.select_item("fun.customtravel")
        # 即使 allow_feature_mods=False，主按钮也可点（改由弹窗确认开启）
        assert dlc_page.primary_button.isEnabled() is True

        # 走阻塞安装模拟弹窗确认一条龙（开启权限 + 清禁用 + 自定义目录热加载 + 同步扩展页）
        dlc_page.install_selected(
            blocking=True, install_base_dir=custom_dir, activate_after_install=True
        )

        assert host.config.get("allow_feature_mods") is True
        assert mods_state.is_enabled(root, "fun.customtravel") is True
        assert "fun.customtravel" in host.features.features
        assert ext_page.has_tab("extension:customtravel") is True
        assert dlc_page.primary_button.text() == "前往扩展设置"
        assert "旅行手账" in dlc_page.action_status.text()

        # 点击「前往扩展设置」直达扩展管理里的「旅行青蛙」子页
        dlc_page._on_primary_clicked()
        assert ext_page.current_key() == "extension:customtravel"

        # 取消设置窗不回滚已开启的 allow_feature_mods
        dialog.reject()
        assert host.config.get("allow_feature_mods") is True
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()


def test_dlc_one_stop_activation_for_model_runtime_and_standalone(
    app, tmp_path: Path, monkeypatch
) -> None:
    from petcore.dlc import installers as dlc_installers

    root = tmp_path / "root"
    pkg_dir = tmp_path / "pkgs"
    pkg_dir.mkdir()

    # 1. standalone_dlc（声明 launch_exe）装完自动启动
    game_zip = pkg_dir / "travel-standalone.zip"
    import zipfile

    with zipfile.ZipFile(game_zip, "w") as zf:
        zf.writestr("TravelFeiyu/TravelFeiyu.exe", b"MZ")
    game_raw = game_zip.read_bytes()
    game_sha = hashlib.sha256(game_raw).hexdigest()

    # 2. local_llm_model（装完自动设为当前模型，有运行时自动启动）
    gguf_file = pkg_dir / "tiny.gguf"
    gguf_file.write_bytes(b"GGUF-DATA")
    gguf_sha = hashlib.sha256(b"GGUF-DATA").hexdigest()

    payload = {
        "schema": 1,
        "items": [
            {
                "id": "travel-standalone",
                "kind": "standalone_dlc",
                "name": "旅行肥鱼独立版",
                "version": "2.1.0",
                "filename": game_zip.name,
                "size": len(game_raw),
                "sha256": game_sha,
                "urls": [f"https://github.com/MerZlin/dsh-pet-mod/releases/download/v1/{game_zip.name}"],
                "meta": {"launch_exe": "TravelFeiyu.exe"},
            },
            {
                "id": "tiny-model",
                "kind": "local_llm_model",
                "name": "Tiny Model",
                "version": "1.0.0",
                "filename": "tiny.gguf",
                "size": len(b"GGUF-DATA"),
                "sha256": gguf_sha,
                "urls": ["https://hf-mirror.com/org/repo/resolve/main/tiny.gguf"],
                "meta": {"entry_file": "tiny.gguf", "alias": "tiny"},
            },
        ],
    }
    index = dlc_model.parse_dlc_index(payload)
    launched: list[str] = []
    started_models: list[str] = []

    monkeypatch.setattr(
        dlc_installers,
        "launch_standalone_dlc",
        lambda _root, item_id: (
            launched.append(item_id)
            or dlc_installers.DlcActionOutcome(True, f"已启动 {item_id}", item_id=item_id)
        ),
    )

    host = _host(root)
    host.dlc_fetcher = lambda *_a, **_k: DlcIndexResult(
        index=index, origin="https://github.com/MerZlin/dsh-pet-mod/dlc-index.json", fetched_at=time.time()
    )

    def _download(item, dest, **_k):
        if item.id == "tiny-model":
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "tiny.gguf").write_bytes(b"GGUF-DATA")
            return dest
        return game_zip

    host.dlc_downloader = _download
    page = DlcPage(host)
    try:
        # 注入已就绪运行时与启动桩
        from petcore.dlc.llm_service import LlmStatus

        monkeypatch.setattr(page._llm, "resolve_runtime_binary", lambda *_a, **_k: tmp_path / "llama-server.exe")
        monkeypatch.setattr(
            page._llm,
            "start",
            lambda model_id, **_k: (
                started_models.append(model_id)
                or LlmStatus(state="running", model_id=model_id, model_name="Tiny Model")
            ),
        )

        page.refresh(blocking=True, force=True)

        # standalone_dlc 装完立即启动
        page.select_item("travel-standalone")
        page.install_selected(blocking=True, activate_after_install=True)
        assert launched == ["travel-standalone"]
        assert "已立即启动" in page.action_status.text()

        # local_llm_model 装完设为默认并立即启动本地对话（取消设置不回滚）
        page.select_item("tiny-model")
        page.install_selected(blocking=True, activate_after_install=True)
        assert host.config.get("local_llm_active_model_id") == "tiny-model"
        assert page._initial_active_model == "tiny-model"
        assert started_models == ["tiny-model"]
        assert "启动本地对话" in page.action_status.text()
    finally:
        page.dispose()
        page.deleteLater()


def test_real_core_host_load_user_mods_accepts_custom_dlc_dir(app, tmp_path: Path) -> None:
    """直接穿过真实的 CoreHost._feature_startup_tasks()，确保自定义 DLC 目录扩展不被静默跳过。"""
    import json
    import zipfile

    from petcore.config import Config
    from petcore.contracts.host import HostPorts
    from petcore.dlc import installers as dlc_installers
    from petcore.ui.app import CoreHost

    root = tmp_path / "root"
    custom_dir = tmp_path / "MyCustomDlc"
    custom_dir.mkdir()

    mod_zip = tmp_path / "fun.realhost-1.0.0.zip"
    manifest = {
        "schema": 1,
        "id": "fun.realhost",
        "kind": "feature",
        "name": "Real Host Test",
        "version": "1.0.0",
        "api_version": "1",
        "core_requires": ">=0.1.0,<2.0.0",
        "author": "official",
        "execution": "host-only",
        "entrypoint": mod_entries.PACKAGE_CREATE_HOST,
        "capabilities": ["settings.read"],
    }
    code = (
        "from petcore.contracts.feature import FeatureDefinition\n"
        "def create_host(_ctx):\n"
        "    return FeatureDefinition(owner='fun.realhost')\n"
    )
    with zipfile.ZipFile(mod_zip, "w") as zf:
        zf.writestr("mod.json", json.dumps(manifest))
        zf.writestr("host/__init__.py", code)
    raw = mod_zip.read_bytes()
    item = dlc_model.DlcItem(
        id="fun.realhost",
        kind=dlc_model.KIND_FEATURE_MOD,
        name="Real Host Test",
        version="1.0.0",
        files=(
            dlc_model.DlcFile(
                filename=mod_zip.name,
                size=len(raw),
                sha256=hashlib.sha256(raw).hexdigest(),
                urls=("https://github.com/MerZlin/dsh-pet-mod/releases/download/v1/fun.realhost-1.0.0.zip",),
            ),
        ),
        meta={"mod_id": "fun.realhost"},
    )
    outcome = dlc_installers.install_dlc_item(
        root, item, mod_zip, allow_feature=True, install_base_dir=custom_dir
    )
    assert outcome.ok is True

    cfg = Config(root, {"allow_feature_mods": True})
    core_host = CoreHost(app, cfg, root, ())
    core_host.window = object()
    core_host.ports = HostPorts()
    try:
        core_host.load_content()
        _load_builtins, load_user_mods, _publish = core_host.feature_load_steps()
        load_user_mods()
        assert core_host.features is not None
        assert "fun.realhost" in core_host.features.features
    finally:
        if core_host.features is not None:
            core_host.features.stop()


def test_async_reload_keeps_gui_alive_and_applies_on_owner_thread(app, tmp_path):
    from PySide6.QtCore import QEventLoop, QThread, QTimer
    from petcore.config import Config
    from petcore.ui.app import CoreHost

    host = CoreHost(app, Config(tmp_path, {}), tmp_path, ())
    loop = QEventLoop()
    events = []
    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(loop.quit)

    def done(error):
        events.append((error, QThread.currentThread() == app.thread(), bool(host.characters())))
        loop.quit()

    QTimer.singleShot(0, lambda: events.append("paint"))
    host.reload_mods_async(done)
    assert not events
    timer.start(30000)
    loop.exec()
    assert events == ["paint", (None, True, True)]


def test_install_zip_async_activates_character_without_restarting_features(app, tmp_path):
    from PySide6.QtCore import QEventLoop, QTimer
    from petcore.config import Config
    from petcore.contracts.host import HostPorts
    from petcore.mods.feature import FeatureManager
    from petcore.ui.app import CoreHost

    root = tmp_path / "data"
    host = CoreHost(app, Config(root, {}), root, ())
    features = host.features = FeatureManager(HostPorts())
    package = tmp_path / "hero.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("videos/idle/idle.webm", b"webm")
        archive.writestr("videos/manifest.json", '{"body_box":[0,0,10,10]}')
    item = dlc_model.DlcItem(
        id="hero", kind=dlc_model.KIND_CHARACTER_PACK, name="Hero", version="1.0.0",
        files=(dlc_model.DlcFile(filename=package.name, size=package.stat().st_size,
            sha256=hashlib.sha256(package.read_bytes()).hexdigest(), urls=()),),
    )
    page = DlcPage(host, downloader=lambda *_args, **_kw: package)
    try:
        page._items = [item]
        page._refresh_list()
        page.select_item(item.id)
        page.install_selected(install_base_dir=tmp_path / "custom", activate_after_install=True)
        loop = QEventLoop()
        timer = QTimer()
        timer.timeout.connect(lambda: None if page._busy or page._jobs else loop.quit())
        timer.start(10)
        QTimer.singleShot(30000, loop, loop.quit)
        loop.exec()
        timer.stop()
        assert not page._busy and not page._jobs
        assert host.config.get("character") == "hero", page.action_status.text()
        assert host.features is features
        assert "已立即切换" in page.action_status.text()
    finally:
        page.dispose()
        page.deleteLater()
        app.processEvents()


def test_dlc_list_status_badges_roles_palette_and_placeholder(app, tmp_path: Path) -> None:
    root = tmp_path / "root"
    pkg = tmp_path / "packages"
    pkg.mkdir()
    sha, size = _sample_zip(pkg / "demo.zip")

    def entry(item_id: str, name: str, version: str) -> dict:
        return {
            "id": item_id,
            "kind": "feature_mod",
            "name": name,
            "version": version,
            "filename": "demo.zip",
            "size": size,
            "sha256": sha,
            "urls": ["https://github.com/MerZlin/Animations/releases/download/v1/demo.zip"],
        }

    index = dlc_model.parse_dlc_index(
        {"schema": 1, "items": [entry("upd", "演示可更新", "2.0.0"), entry("inst", "演示已安装", "1.0.0"), entry("off", "演示未安装", "1.0.0")]}
    )
    page = DlcPage(_host(root))
    try:
        page._items = list(index.items)
        states = {
            "upd": dlc_model.DlcItemState(
                dlc_model.STATE_UPDATE, installed_version="1.0.0", latest_version="2.0.0"
            ),
            "inst": dlc_model.DlcItemState(
                dlc_model.STATE_INSTALLED, installed_version="1.0.0", latest_version="1.0.0"
            ),
            "off": dlc_model.DlcItemState(dlc_model.STATE_AVAILABLE),
        }
        page._state_for = lambda item: states[item.id]
        page._refresh_list()
        assert page.dlc_list.count() == 3
        rows = {
            page.dlc_list.item(i).data(Qt.ItemDataRole.UserRole): page.dlc_list.item(i)
            for i in range(page.dlc_list.count())
        }
        assert rows["upd"].data(_DLC_ROLE_STATE) == dlc_model.STATE_UPDATE
        assert rows["upd"].data(_DLC_ROLE_BADGE) == "可更新"
        assert "v1.0.0→v2.0.0" in rows["upd"].data(_DLC_ROLE_TEXT)
        assert rows["upd"].text().startswith("可更新 演示可更新")
        assert rows["inst"].data(_DLC_ROLE_BADGE) == "已安装"
        assert rows["off"].data(_DLC_ROLE_BADGE) == "未安装"
        assert "演示未安装" in rows["off"].text()

        page.dlc_list.resize(520, 180)
        assert not page.dlc_list.grab().isNull()

        for dark in (False, True):
            tokens = DARK if dark else LIGHT
            ok = _badge_palette(dlc_model.STATE_INSTALLED, dark)
            off = _badge_palette(dlc_model.STATE_AVAILABLE, dark)
            upd = _badge_palette(dlc_model.STATE_UPDATE, dark)
            assert ok == (tokens["badge_ok_bg"], tokens["badge_ok_fg"])
            assert off == (tokens["badge_off_bg"], tokens["badge_off_fg"])
            assert upd == (tokens["badge_update_bg"], tokens["badge_update_fg"])
            assert len({ok[0], off[0], upd[0]}) == 3
            assert len({ok[1], off[1], upd[1]}) == 3

        page._items = []
        page._refresh_list()
        assert page.dlc_list.count() == 1
        assert "暂无可显示的资源" in page.dlc_list.item(0).text()
        assert page.dlc_list.item(0).data(_DLC_ROLE_STATE) is None
        assert not page.dlc_list.grab().isNull()
    finally:
        page.dispose()
        page.deleteLater()


def test_queued_llm_running_does_not_reenable_after_stop(app, tmp_path):
    import threading

    root = tmp_path / "root"
    host = _host(root)
    service = LocalLlmService(root, config=host.config)
    page = DlcPage(host, llm_service=service)
    try:
        running = LlmStatus(state="running", port=9931, model_name="old")
        worker = threading.Thread(target=service._publish, args=(service._generation, running))
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        assert service.status() is running
        page._stop_llm()
        app.processEvents()
        assert service.status().state == "stopped"
        assert "未运行" in page.llm_status_label.text()
        assert not page.stop_llm_button.isEnabled()
    finally:
        page.dispose()
        page.deleteLater()
