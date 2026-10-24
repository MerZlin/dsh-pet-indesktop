# -*- coding: utf-8 -*-
"""「角色与素材」二期：删除 / 启用停用 / 更新提示 的回归测试。

复用既有契约：活动包指针 ``active.json``（启用=写指针，停用=删指针回退内置素材）、
``pack_download`` 的安装/校验、``packs-index.json`` 的清单。**不新增第二套包格式、
不新增第二套安装器**，本文件只锁三条新行为与它们的失败终态。
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from pet import character_packs_page as page
from pet import pack_download as pd


def _clip(pack: Path, name: str, category: str) -> dict:
    d = pack / "anim" / category / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "f_0001.webp").write_bytes(b"x")
    from pet import frameseq_provision

    (d / "meta.json").write_text(json.dumps(
        {"fps": 24.0, "frames": 1, "content_sha": "a" * 64,
         "encoder": frameseq_provision.ENCODER_DESC}), encoding="utf-8")
    return {"name": name, "category": category, "dir": f"anim/{category}/{name}",
            "frames": 1, "key_every": 12, "part": "core",
            "content_sha": "a" * 64, "bytes": 1}


def _make_pack(root: Path, cid: str, folder: str, *, complete: bool = True) -> Path:
    """造一个可激活的角色包（core 五类闭包齐全，或只装 extra 的不完整版）。"""
    pack = root / cid / folder
    pack.mkdir(parents=True, exist_ok=True)
    if complete:
        clips = [_clip(pack, name, cat) for name, cat in (
            ("待机", "idle"), ("走路", "move"), ("转身", "turn"),
            ("点击", "click"), ("拖拽", "drag"))]
        parts = ["core"]
    else:
        clips = [_clip(pack, "新段", "random")]
        clips[0]["part"] = "extra"
        parts = ["extra"]
    (pack / "character.json").write_text(json.dumps({
        "schema": 1, "id": cid, "name": "深深", "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": parts, "clips": clips}, ensure_ascii=False), encoding="utf-8")
    return pack


# ------------------------------------------------------------------------ 启用/停用
def test_disable_pack_removes_pointer_and_reports(tmp_path, monkeypatch):
    """停用 = 删掉活动指针（回退内置素材），不是删除素材。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.enable_pack(pack) is True
    assert (pack.parent / "active.json").is_file()
    ok, text = page.disable_pack("shenshen")
    assert ok is True
    assert "内置" in text
    assert not (pack.parent / "active.json").exists()
    assert pack.is_dir(), "停用不许删素材"
    assert page.installed_packs(root)[0]["active"] is False


def test_disable_pack_without_pointer_is_honest(tmp_path, monkeypatch):
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    ok, text = page.disable_pack("shenshen")
    assert ok is False, "本来就没启用 → 不许伪装成功"
    assert "没有" in text or "未启用" in text


# ---------------------------------------------------------------------------- 删除
def test_delete_pack_schedules_and_startup_cleans_it(tmp_path, monkeypatch):
    """删除是"安排"：当场只写标记，下次启动清理时才真的删目录。"""
    from pet import app as app_mod

    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    ok, text = page.delete_pack(pack)
    assert ok is True and "已安排删除" in text and "下次启动" in text, text
    assert pack.is_dir(), "当场绝不删素材"
    assert page.installed_packs(root) and page.pending_deletions(root)

    assert app_mod._cleanup_requested_pack_deletions() == ["shenshen/1.0.0-base-640x360"]
    assert not pack.exists()
    assert page.installed_packs(root) == []
    assert page.pending_deletions(root) == []


def test_delete_pack_refuses_active_one(tmp_path, monkeypatch):
    """活动包不许直接删（否则用户下次启动突然没素材了，且不知道为什么）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.enable_pack(pack) is True
    ok, text = page.delete_pack(pack)
    assert ok is False
    assert "停用" in text
    assert pack.is_dir()


def test_delete_pack_refuses_path_outside_characters_root(tmp_path, monkeypatch):
    """删除是破坏性动作：目标必须真的是角色包目录（不许删到根之外）。"""
    root = tmp_path / "chars"
    root.mkdir(parents=True)
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    outside = tmp_path / "elsewhere" / "2.0.0-base-640x360"
    outside.mkdir(parents=True)
    (outside / "character.json").write_text("{}", encoding="utf-8")
    ok, text = page.delete_pack(outside)
    assert ok is False
    assert "角色包目录" in text
    assert outside.is_dir(), "越界目标绝不许被删"


def test_delete_pack_reports_marker_write_failure(tmp_path, monkeypatch):
    """标记写不进去（占用/权限）必须如实返回失败，不许当"已安排"。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    marker = page.pack_runtime.request_path(pack)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.mkdir()          # 文件位置被目录占了 → 真实写入错误

    ok, text = page.delete_pack(pack)
    assert ok is False
    assert "失败" in text and "已安排" not in text, text
    assert pack.is_dir()


# ----------------------------------------------------------------------- 更新提示
def _pack_obj(version: str, *, canvas=(640, 360), variant="base") -> pd.Pack:
    return pd.Pack(id="shenshen", name="深深", variant=variant, version=version,
                   canvas=canvas, pipeline="unblend-white-v6",
                   format="lossless-frame-v1", app_min="0",
                   parts=(pd.Part(name="core", urls=("https://cdn.jsdelivr.net/x",),
                                  bytes=1, sha256="a" * 64),))


def test_available_updates_detects_newer_version(tmp_path):
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "1.0.0-base-640x360")
    rows = page.installed_packs(root)
    updates = page.available_updates(rows, [_pack_obj("2.0.0")])
    assert updates == {"shenshen/1.0.0-base-640x360": "2.0.0"}


def test_available_updates_ignores_same_and_older(tmp_path):
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "2.0.0-base-640x360")
    rows = page.installed_packs(root)
    assert page.available_updates(rows, [_pack_obj("2.0.0")]) == {}
    assert page.available_updates(rows, [_pack_obj("1.5.0")]) == {}


def test_available_updates_ignores_other_variant_or_canvas(tmp_path):
    """不同变体/分辨率是**另一条产品线**，不算这一套的更新。"""
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "1.0.0-base-640x360")
    rows = page.installed_packs(root)
    assert page.available_updates(rows, [_pack_obj("2.0.0", variant="winter")]) == {}
    assert page.available_updates(rows, [_pack_obj("2.0.0", canvas=(1280, 720))]) == {}


def test_available_updates_takes_newest_of_many(tmp_path):
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "1.0.0-base-640x360")
    rows = page.installed_packs(root)
    updates = page.available_updates(rows, [_pack_obj("1.5.0"), _pack_obj("2.1.0")])
    assert updates == {"shenshen/1.0.0-base-640x360": "2.1.0"}


# ------------------------------------------------------------------ 下载暂停/重试
def test_download_part_cancel_keeps_partial_for_resume(tmp_path):
    """暂停 = 中止这次下载但**保留断点**（不是失败、不删半成品）。"""
    payload = b"x" * 4096
    calls = {"n": 0}

    part = pd.Part(name="core.zip", urls=("https://cdn.jsdelivr.net/x",),
                   bytes=len(payload), sha256="a" * 64)

    def fake_one(url, partial, part_, *, timeout, progress, cancel=None):
        partial.parent.mkdir(parents=True, exist_ok=True)
        with partial.open("wb") as fh:
            fh.write(payload[:2048])       # 先落一半
        calls["n"] += 1

    import pet.pack_download as pdm

    original = pdm._download_one
    pdm._download_one = fake_one
    try:
        with pytest.raises(pd.DownloadCancelled):
            pd.download_part(part, tmp_path, cancel=lambda: True)
    finally:
        pdm._download_one = original
    partial = tmp_path / "core.zip.part"
    assert partial.is_file(), "暂停必须保留断点"
    assert partial.stat().st_size == 2048
    assert calls["n"] == 1


def test_download_part_cancel_not_retried_as_transient(tmp_path):
    """取消必须立刻收口：不许被断流重试逻辑吞成"重试 10 次"。"""
    payload = b"y" * 100
    attempts = {"n": 0}

    def fake_one(url, partial, part_, *, timeout, progress, cancel=None):
        attempts["n"] += 1
        partial.parent.mkdir(parents=True, exist_ok=True)
        partial.write_bytes(b"y" * 10)
        raise pd.DownloadCancelled("用户暂停")

    import pet.pack_download as pdm

    part = pd.Part(name="core.zip", urls=("https://cdn.jsdelivr.net/x",),
                   bytes=len(payload), sha256="a" * 64)
    original = pdm._download_one
    pdm._download_one = fake_one
    try:
        with pytest.raises(pd.DownloadCancelled):
            pd.download_part(part, tmp_path)
    finally:
        pdm._download_one = original
    assert attempts["n"] == 1


# ------------------------------------------------------------------ 音效空态提示
def test_sound_status_line_reports_empty_state(tmp_path, monkeypatch):
    """角色与素材页要如实显示动作音效空态（不伪造"已就绪"）。"""
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    text = page.action_sound_status(root)
    assert "0" in text and ("未提供" in text or "没有" in text)


# ---------------------------------------------------------------- 页面终态（Qt）
@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def _buttons(widget) -> list[str]:
    from PySide6.QtWidgets import QPushButton
    return [b.text() for b in widget.findChildren(QPushButton)]


def _labels(widget) -> list[str]:
    from PySide6.QtWidgets import QLabel
    return [lb.text() for lb in widget.findChildren(QLabel)]


def test_installed_card_offers_enable_and_delete(tmp_path, monkeypatch, qapp):
    """已安装卡片：未启用 → 「使用这套」+「删除」；启用后 → 「停用」。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    monkeypatch.setenv(page.ENV_REGISTRY, "https://example.invalid/reg.json")
    monkeypatch.setattr(page, "_registry_parts", lambda urls: [])

    w = page.build_content(None)
    try:
        texts = _buttons(w)
        assert "使用这套" in texts and "删除" in texts, texts
        assert page.enable_pack(pack) is True
    finally:
        w.deleteLater()
        qapp.processEvents()

    # 启用后重建（页面里「使用这套」成功后会刷新；这里直接验重建后的新状态）
    w2 = page.build_content(None)
    try:
        assert "停用" in _buttons(w2), _buttons(w2)
    finally:
        w2.deleteLater()
        qapp.processEvents()


def test_delete_cancel_keeps_pack_and_says_so(tmp_path, monkeypatch, qapp):
    """删除必须**先确认**；用户选取消 → 素材还在，且卡片如实写「已取消删除」。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.No)
    card = page._PackCard("标清角色包 · 2.0.0", "", "")
    page._on_delete_clicked(pack, card)
    assert pack.is_dir(), "取消删除后素材必须还在"
    assert "已取消删除" in card._info.text()


def test_delete_confirm_honours_refusal(tmp_path, monkeypatch, qapp):
    """活动包被拒时，页面上要显示真实原因（不是静默失败）。"""
    root = tmp_path / "chars"
    pack = _make_pack(root, "shenshen", "2.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    assert page.enable_pack(pack) is True
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "question",
                        lambda *a, **k: QMessageBox.StandardButton.Yes)
    card = page._PackCard("标清角色包 · 2.0.0", "", "")
    page._on_delete_clicked(pack, card)
    assert pack.is_dir()
    assert "停用" in card._info.text()


def test_update_badge_appears_after_registry(tmp_path, monkeypatch, qapp):
    root = tmp_path / "chars"
    _make_pack(root, "shenshen", "1.0.0-base-640x360")
    monkeypatch.setenv("PET_PACK_DIR", str(root))
    monkeypatch.setenv(page.ENV_REGISTRY, "https://example.invalid/reg.json")
    monkeypatch.setattr(page, "_registry_parts", lambda urls: [])

    w = page.build_content(None)
    try:
        from PySide6.QtCore import QObject
        section = next(c for c in w.findChildren(QObject)
                       if isinstance(c, page._DownloadSection))
        pack = _pack_obj("2.0.0")
        section._on_loaded([(pack, pack.parts[0])])
        qapp.processEvents()
        assert any("可更新 2.0.0" in t for t in _labels(w)), _labels(w)[:12]
    finally:
        w.deleteLater()
        qapp.processEvents()


def test_downloader_button_states(qapp, tmp_path):
    """下载按钮的三个终态：暂停 / 失败重试 / 已安装。"""
    part = pd.Part(name="core", urls=("https://cdn.jsdelivr.net/x",),
                   bytes=1024, sha256="a" * 64)
    dl = page._Downloader(part, tmp_path)
    try:
        dl.paused.emit("已暂停（断点已保留）")
        assert dl.button().text() == "继续下载"
        assert dl.button().isEnabled() is True
        dl.done.emit("失败：网络连接多次中断（已保留断点），请重试", False)
        assert dl.button().text() == "重试"
        assert dl.button().isEnabled() is True
        dl.done.emit("已安装，重启后生效", True)
        assert dl.button().text() == "已安装"
        assert dl.button().isEnabled() is False
    finally:
        dl.deleteLater()
        qapp.processEvents()


def test_batch_downloader_pause_states(qapp, tmp_path):
    """「一键下载全部」同样有暂停/继续/失败重试三个终态。"""
    pack = pd.Pack(id="shenshen", name="深深", variant="base", version="2.0.0",
                   canvas=(640, 360), pipeline="unblend-white-v6",
                   format="lossless-frame-v1", app_min="0",
                   parts=(pd.Part(name="core", urls=("https://cdn.jsdelivr.net/x",),
                                  bytes=1024, sha256="a" * 64),))
    batch = page._BatchDownloader(pack, pack.parts, tmp_path)
    try:
        batch.paused.emit("已暂停（断点已保留）")
        assert batch.button().text() == "继续下载"
        assert batch.button().isEnabled() is True
        batch.done.emit("失败：网络连接多次中断（已保留断点），请重试", False)
        assert batch.button().text() == "重试"
        batch.done.emit("全部已安装，重启后生效", True)
        assert "一键下载全部" in batch.button().text()
        assert batch.button().isEnabled() is False
    finally:
        batch.deleteLater()
        qapp.processEvents()
