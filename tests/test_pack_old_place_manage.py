# -*- coding: utf-8 -*-
"""旧位置（写入根之外的角色根）里那套素材的**可管理性**（R4-Packs 反例）。

多根只做了一半的样子是这样的：设置页把旧位置的包**列出来**（这部分早就有测试
钉着），但管理动作仍只认写入根——

1. 「停用」只删 ``characters_root()/<id>/active.json``。旧位置的包被启用时指针
   留在旧根里 → 停用答"本来就没启用"，而删除又答"这套正在使用：先点停用再删除"
   ⇒ 用户被卡在两条互相推诿的路径之间，只能手改文件（或永远删不掉那套素材）。
2. 补装分件只往写入根装。``<id>/<版本>`` 是**一套素材**的身份：同一套在旧根里
   已有 6 个分件、新下的一段落进写入根，就变成两个目录各一份 ``character.json``，
   谁都不闭环（新目录只有那一段、旧目录缺这一段），设置页把它列成两个包，
   卡片的预览也读不到（读的是写入根那个空目录）。

两条的判据都是"这类素材装过的每个根都要看"，不是"写入根 + 一处特判"。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from pet import catalog
from pet import character_packs_page as page
from pet import pack_download as pd
from pet import pack_runtime

CID = "packloc"
FOLDER = "1.0.0-base-640x360"


# ------------------------------------------------------------------ 夹具/造包
@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """把"用户数据目录"的所有来源钉到临时目录，并清掉根判定缓存。"""
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("PET_PACK_DIR", raising=False)
    pack_runtime.reset_characters_root_cache()
    yield appdata
    pack_runtime.reset_characters_root_cache()


def _make_pack(root: Path, folder: str = FOLDER) -> Path:
    """一个 core 闭包齐全的角色包版本目录（能过 ``set_active`` 的门槛）。"""
    from pet import frameseq_provision

    pack = root / CID / folder
    pack.mkdir(parents=True, exist_ok=True)
    clips = []
    for name, cat in (("待机", "idle"), ("走路", "move"), ("转身", "turn"),
                      ("点击", "click"), ("拖拽", "drag")):
        d = pack / "anim" / cat / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "f_0001.webp").write_bytes(b"x")
        (d / "meta.json").write_text(json.dumps(
            {"fps": 24.0, "frames": 1, "encoder": frameseq_provision.ENCODER_DESC}),
            encoding="utf-8")
        clips.append({"name": name, "category": cat, "dir": f"anim/{cat}/{name}",
                      "frames": 1, "key_every": 12, "part": "core",
                      "content_sha": "a" * 64, "bytes": 1})
    (pack / "character.json").write_text(json.dumps({
        "schema": 1, "id": CID, "name": "深深", "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": ["core"], "clips": clips}, ensure_ascii=False), encoding="utf-8")
    return pack


def _set_active_pointer(root: Path, folder: str = FOLDER) -> None:
    """直接把活动指针写进某个角色根（= 4.4 升级上来时盘上的既有状态）。"""
    (root / CID).mkdir(parents=True, exist_ok=True)
    (root / CID / "active.json").write_text(
        json.dumps({"use": folder}, ensure_ascii=False), encoding="utf-8")


def _old_place(tmp_path, monkeypatch) -> Path:
    """钉出"程序目录 = 写入根、用户数据目录 = 旧位置"的两根现场。"""
    exe = tmp_path / "D-drive" / "dsh-pet.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    pack_runtime.reset_characters_root_cache()
    legacy = catalog.user_characters_dir()
    assert legacy != pack_runtime.characters_root()
    return legacy


# ------------------------------------------------ 1. 旧位置的活动包必须停得掉
def test_active_pack_in_the_old_place_can_be_disabled(tmp_path, monkeypatch, isolated):
    """旧位置里启用的那套：停用要真的删掉**旧根**里的指针，删除才能继续。"""
    legacy = _old_place(tmp_path, monkeypatch)
    pack = _make_pack(legacy)
    _set_active_pointer(legacy)
    assert (legacy / CID / "active.json").is_file()

    assert page.delete_refusal(pack), "正在使用的包不许直接安排删除"

    ok, text = page.disable_pack(CID)
    assert ok, f"旧位置的启用包必须停得掉，实际答复：{text}"
    assert not (legacy / CID / "active.json").exists()
    assert pack.is_dir(), "停用只删指针，素材必须原样留着"
    assert page.delete_refusal(pack) == "", "停用后删除就不该再被拒"
    ok, text = page.delete_pack(pack)
    assert ok, text
    assert pack_runtime.is_delete_requested(pack)


def test_disable_reports_honestly_when_no_root_has_a_pointer(
        tmp_path, monkeypatch, isolated):
    """没有指针就要说没有（不许因为多了几个根就假报成功）。"""
    legacy = _old_place(tmp_path, monkeypatch)
    _make_pack(legacy)
    ok, text = page.disable_pack(CID)
    assert ok is False
    assert "没有启用" in text, text


# ------------------------------------ 2. 补装分件不许把一套素材拆到两个根
def test_pack_install_target_stays_in_the_old_place(tmp_path, monkeypatch, isolated):
    """同一套已经装在旧位置：补装必须落回旧位置（否则一套变两个目录）。"""
    legacy = _old_place(tmp_path, monkeypatch)
    pack = _make_pack(legacy)
    write_root = pack_runtime.characters_root()

    target = page.pack_install_target(CID, FOLDER)
    assert Path(target) == pack, f"补装落点必须是已有的那套（{pack}），实际 {target}"
    assert not (write_root / CID / FOLDER).exists(), "写入根不许出现第二份同一套"


def test_pack_install_target_uses_the_write_root_for_a_new_pack(
        tmp_path, monkeypatch, isolated):
    """没装过的包照旧落写入根（别把"已经在某处"当成"哪里都行"）。"""
    _old_place(tmp_path, monkeypatch)
    write_root = pack_runtime.characters_root()
    assert Path(page.pack_install_target(CID, FOLDER)) == write_root / CID / FOLDER


def test_pack_install_target_prefers_the_active_copy_of_a_split_pack(
        tmp_path, monkeypatch, isolated):
    """已经拆成两处的历史现场：后续补装集中在**启用中**的那一套，不再继续分叉。"""
    legacy = _old_place(tmp_path, monkeypatch)
    write_root = pack_runtime.characters_root()
    old_pack = _make_pack(legacy)
    _make_pack(write_root)
    _set_active_pointer(legacy)

    assert Path(page.pack_install_target(CID, FOLDER)) == old_pack


def test_download_card_installs_missing_parts_into_the_old_place(
        tmp_path, monkeypatch, isolated):
    """「可下载」区块给旧位置那套补分件时，下载器的落点必须是旧位置那个目录。"""
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

    legacy = _old_place(tmp_path, monkeypatch)
    pack = _make_pack(legacy)
    monkeypatch.setattr(page._RegistryLoader, "start", lambda self: None)
    app = QApplication.instance() or QApplication([])
    content = QWidget()
    layout = QVBoxLayout(content)
    section = page._DownloadSection([], layout, content)
    try:
        registry = {"schema": 1, "packs": [{
            "id": CID, "name": "深深", "variant": "base", "version": "1.0.0",
            "canvas": [640, 360], "pipeline": "unblend-white-v6",
            "format": "lossless-frame-v1", "app_min": "4.4.0",
            "parts": [
                {"name": "core", "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
                 "bytes": 100, "sha256": "c" * 64},
                {"name": "extra", "url": "https://cdn.jsdelivr.net/gh/x/y@main/extra.zip",
                 "bytes": 100, "sha256": "d" * 64},
            ],
        }]}
        entries = [(p, part) for p in pd.parse_registry(registry) for part in p.parts]
        section._on_loaded(entries)
        targets = {Path(w._target) for w in content.findChildren(page._Downloader)}
        batches = {Path(w._target) for w in content.findChildren(page._BatchDownloader)}
        assert targets | batches, "补装入口必须建出来"
        assert targets == {pack}, f"分件下载落点必须是旧位置那套：{targets}"
        assert batches == {pack}, f"一键下载落点必须是旧位置那套：{batches}"
        # 旧位置那套只装了 core：状态行必须按"已有的落点"数，而不是按空目录数
        texts = [lb.text() for lb in content.findChildren(QLabel)]
        assert any("已装 1/2 个分件" in t for t in texts), texts[:8]
    finally:
        content.deleteLater()
        app.processEvents()


def test_download_card_hides_download_for_an_old_place_pack_marked_for_deletion(
        tmp_path, monkeypatch, isolated):
    """旧位置那套已安排删除 → 「可下载」里不许再给下载/更新入口。

    标记与包在一起（都在旧根），所以判据必须对着**这套所在的目录**看。只对写入根
    看的话，这里会照常出现下载按钮：点下去装了新内容，下次启动连同目录一起被删
    ——用户白下几百 MB，还以为装好了。
    """
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

    legacy = _old_place(tmp_path, monkeypatch)
    pack = _make_pack(legacy)
    assert pack_runtime.request_delete(pack) is None
    assert pack_runtime.is_delete_requested(pack)
    monkeypatch.setattr(page._RegistryLoader, "start", lambda self: None)
    app = QApplication.instance() or QApplication([])
    content = QWidget()
    layout = QVBoxLayout(content)
    section = page._DownloadSection([], layout, content)
    try:
        registry = {"schema": 1, "packs": [{
            "id": CID, "name": "深深", "variant": "base", "version": "1.0.0",
            "canvas": [640, 360], "pipeline": "unblend-white-v6",
            "format": "lossless-frame-v1", "app_min": "4.4.0",
            "parts": [{"name": "core",
                       "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
                       "bytes": 100, "sha256": "c" * 64}],
        }]}
        entries = [(p, part) for p in pd.parse_registry(registry) for part in p.parts]
        section._on_loaded(entries)
        assert not content.findChildren(page._Downloader), \
            "已安排删除的旧位置包不许再出现分件下载按钮"
        assert not content.findChildren(page._BatchDownloader), \
            "已安排删除的旧位置包不许再出现一键下载按钮"
        texts = [lb.text() for lb in content.findChildren(QLabel)]
        assert any("已安排删除" in t for t in texts), texts[:8]
    finally:
        content.deleteLater()
        app.processEvents()


def _download_card(section, *, parts: list[dict]):
    """把一条注册表条目喂给「可下载」区块（不起网络、不起线程）。"""
    registry = {"schema": 1, "packs": [{
        "id": CID, "name": "深深", "variant": "base", "version": "1.0.0",
        "canvas": [640, 360], "pipeline": "unblend-white-v6",
        "format": "lossless-frame-v1", "app_min": "4.4.0", "parts": parts,
    }]}
    entries = [(p, part) for p in pd.parse_registry(registry) for part in p.parts]
    section._on_loaded(entries)


def test_download_card_offers_nothing_for_a_fully_installed_old_place_pack(
        tmp_path, monkeypatch, isolated):
    """旧位置里**已经装全**的那套：「可下载」不许再给下载入口（#457）。

    实机现场：设置页「已安装」区列着这套素材，同一页的「可下载」却写着
    「已装 0/7 个分件 · 共 1419 MB / 一键下载全部」——"已装"判据只查写入根造成的。
    跨根分件并集修好之后，**用户可见面**上还剩这条要钉：装在旧根里的分件不许
    再以"可下载"的样子出现（不给那一行的下载按钮、计数按盘上真实存在的分件算，
    批量入口点下去也不许真去下载）。

    已知边界（W4 刻意不改，属产品决定）：已装全时卡片级「一键下载全部」的**文案**
    不变，它靠"缺件为空 → 立刻报已是全部安装状态"兜住，不误下任何字节。
    """
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

    legacy = _old_place(tmp_path, monkeypatch)
    _make_pack(legacy)                      # core 且它的 clip 目录全在盘上

    monkeypatch.setattr(page._RegistryLoader, "start", lambda self: None)
    app = QApplication.instance() or QApplication([])
    content = QWidget()
    layout = QVBoxLayout(content)
    section = page._DownloadSection([], layout, content)
    # 重铺卡片与本次断言无关（它会在 done 信号里同步再建一套），且会把被断言的
    # 那个对象推进 deleteLater 队列。换成空实现，让整个用例只观察一套卡片。
    monkeypatch.setattr(section, "_rerender", lambda: None)

    # 记下"有没有真的去下载"：worker 会把异常吞成"失败"文案，所以不能
    # 靠抛异常当判据，必须有账本（否则一旦真去下，红的是下面那条文案断言，
    # 读起来像文案问题）。
    downloads: list[str] = []

    def _record(part, *args, **kwargs):
        downloads.append(part.name)
        raise AssertionError("已经装好的分件不许再走下载")

    monkeypatch.setattr(page.pd, "download_part", _record)
    try:
        _download_card(section, parts=[{
            "name": "core",
            "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
            "bytes": 100, "sha256": "c" * 64,
        }])

        assert not content.findChildren(page._Downloader), \
            "分件已经装在旧位置：不许再给它一个下载按钮"
        texts = [lb.text() for lb in content.findChildren(QLabel)]
        assert any("已装 1/1 个分件" in t for t in texts), texts[:8]
        assert any("已安装" in t for t in texts), texts[:8]

        batches = content.findChildren(page._BatchDownloader)
        assert batches, "批量入口仍在（它要能如实回答已是全部安装）"
        batch = batches[0]
        outcomes: list = []
        batch.done.connect(lambda text, ok: outcomes.append((text, ok)))
        batch._start()
        batch._thread.join(10.0)
        deadline = time.monotonic() + 5.0
        while not outcomes and time.monotonic() < deadline:
            app.processEvents()
        assert [text for text, _ok in outcomes] == ["已是全部安装状态"], (
            f"缺件为空时必须立刻答'已是全部安装状态'，而不是去下载：{outcomes}")
        assert downloads == [], f"已经装好的分件不许再走下载，实际下了 {downloads}"
        assert "已是全部安装状态" in batch.status().text(), batch.status().text()
    finally:
        content.deleteLater()
        app.processEvents()


def test_download_card_offers_only_the_part_missing_from_the_old_place(
        tmp_path, monkeypatch, isolated):
    """只装了一半：已装的那个分件不许出现下载按钮，缺的那个照常给。"""
    from PySide6.QtWidgets import QApplication, QLabel, QVBoxLayout, QWidget

    legacy = _old_place(tmp_path, monkeypatch)
    _make_pack(legacy)                      # 盘上只有 core

    monkeypatch.setattr(page._RegistryLoader, "start", lambda self: None)
    app = QApplication.instance() or QApplication([])
    content = QWidget()
    layout = QVBoxLayout(content)
    section = page._DownloadSection([], layout, content)
    try:
        _download_card(section, parts=[
            {"name": "core",
             "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
             "bytes": 100, "sha256": "c" * 64},
            {"name": "extra",
             "url": "https://cdn.jsdelivr.net/gh/x/y@main/extra.zip",
             "bytes": 100, "sha256": "d" * 64},
        ])

        downloadable = {w._part.name for w in content.findChildren(page._Downloader)}
        assert downloadable == {"extra"}, (
            f"只有缺的那个分件才该有下载按钮，实际 {downloadable}")
        texts = [lb.text() for lb in content.findChildren(QLabel)]
        assert any("已装 1/2 个分件" in t for t in texts), texts[:8]
    finally:
        content.deleteLater()
        app.processEvents()
