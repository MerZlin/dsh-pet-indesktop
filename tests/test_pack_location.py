# -*- coding: utf-8 -*-
"""角色包安装根：优先程序所在目录，不可写才回落用户数据目录（4.5.0 B 线）。

**用户反馈**：设置页下载的素材包默认落在 ``%APPDATA%/…/characters/``，而桌宠本体
装在 D 盘——用户期望素材跟程序放一起。历史决策的理由是"exe 同目录可能受保护、
cwd 会漂移"，但那条理由只该决定**回落**，不该决定**首选**：写不进去可以当场探出来
（用户数据目录永远还在），而把几个 GB 的素材塞进 C 盘用户目录是用户看不到、
也不好自己搬的。

本文件锁的是四条契约：

1. 冻结态安装根 = ``<exe 目录>/characters``；开发态 = ``<cwd>/characters``；
2. 该目录**真的写不进去**（权限拒绝 / 位置被文件占住）→ 回落用户数据目录，
   不是"装到一半失败"；
3. 两条路径下发现链（``catalog``）都能找到刚装好的素材；老用户留在用户数据
   目录的素材也仍然被发现并加载（写根换了不等于旧素材作废）；
4. ``PET_PACK_DIR`` 仍是最高优先级，且**不触发探测**（覆盖不等于探测，不许
   顺带在程序目录建目录）。

探测为什么必须真写一次：``os.access`` 在 Windows 上只看只读属性，对
``Program Files`` 会谎报可写——真到解包时才炸，用户已经等了几个 GB。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

from pet import catalog
from pet import character_pack as cp
from pet import character_packs_page as page
from pet import pack_runtime

CID = "packloc"


# ------------------------------------------------------------------ 夹具/造包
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


def _make_pack(root: Path, cid: str, folder: str) -> Path:
    """一个 core 闭包齐全、可激活的角色包版本目录（发现链要的门槛）。"""
    pack = root / cid / folder
    pack.mkdir(parents=True, exist_ok=True)
    clips = [_clip(pack, name, cat) for name, cat in (
        ("待机", "idle"), ("走路", "move"), ("转身", "turn"),
        ("点击", "click"), ("拖拽", "drag"))]
    (pack / "character.json").write_text(json.dumps({
        "schema": 1, "id": cid, "name": "深深", "canvas": [640, 360], "fps": 24.0,
        "pipeline": "unblend-white-v6", "format": "lossless-frame-v1",
        "parts": ["core"], "clips": clips}, ensure_ascii=False), encoding="utf-8")
    return pack


def _fake_frozen(monkeypatch, exe: Path) -> Path:
    """假装是打包产物：``sys.frozen`` + ``sys.executable`` 指向临时 exe。"""
    exe.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    return exe.parent


@pytest.fixture()
def isolated(tmp_path, monkeypatch):
    """把"用户数据目录"的所有可能来源钉到临时目录，并清掉根判定缓存。"""
    appdata = tmp_path / "appdata"
    appdata.mkdir()
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("PET_PACK_DIR", raising=False)
    pack_runtime.reset_characters_root_cache()
    yield appdata
    pack_runtime.reset_characters_root_cache()


# ------------------------------------------------------- 1. 冻结态：程序目录优先
def test_frozen_program_dir_is_the_install_root(tmp_path, monkeypatch, isolated):
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()

    root = pack_runtime.characters_root()
    assert root == base / "characters"
    assert root.is_dir(), "探测本身就确认了目录可用（不确认就等着解包时炸）"
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_PROGRAM
    assert page.characters_root() == root, "两个入口必须同一个根（写入只有一个）"


def test_dev_mode_uses_cwd(tmp_path, monkeypatch, isolated):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.chdir(tmp_path)
    pack_runtime.reset_characters_root_cache()

    assert pack_runtime.characters_root() == tmp_path / "characters"
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_PROGRAM


# ------------------------------------------------- 2. 程序目录不可写 → 回落用户目录
def test_frozen_unwritable_program_dir_falls_back(tmp_path, monkeypatch, isolated):
    """权限拒绝（``PermissionError``）：不是装到一半失败，而是换根。"""
    base = _fake_frozen(monkeypatch, tmp_path / "ProgramFiles" / "dsh-pet.exe")
    target = base / "characters"
    original = Path.mkdir

    def _deny(self, *args, **kwargs):
        if Path(self) == target:
            raise PermissionError(13, "拒绝访问。", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _deny)
    pack_runtime.reset_characters_root_cache()

    fallback = catalog.user_characters_dir()
    assert pack_runtime.characters_root() == fallback
    assert page.characters_root() == fallback, "两个入口必须同时回落"
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_FALLBACK
    assert tmp_path in fallback.parents, "回落目标就是用户数据目录（用例里已钉住）"
    assert not target.exists()


def test_program_dir_occupied_by_file_falls_back(tmp_path, monkeypatch, isolated):
    """不靠 mock 的真 OS 失败：``characters`` 位置被一个同名文件占住。"""
    base = _fake_frozen(monkeypatch, tmp_path / "occupied" / "dsh-pet.exe")
    (base / "characters").write_text("not a directory", encoding="utf-8")
    pack_runtime.reset_characters_root_cache()

    assert pack_runtime.characters_root() == catalog.user_characters_dir()
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_FALLBACK


def test_dir_creatable_but_file_denied_falls_back(tmp_path, monkeypatch, isolated):
    """目录能建、探针文件写不进去（``Program Files`` 的真实形态）→ 回落。"""
    base = _fake_frozen(monkeypatch, tmp_path / "ACL" / "dsh-pet.exe")

    def _deny(_path):
        raise PermissionError(13, "拒绝访问。", str(_path))

    monkeypatch.setattr(pack_runtime, "_open_exclusive", _deny)
    pack_runtime.reset_characters_root_cache()

    assert pack_runtime.characters_root() == catalog.user_characters_dir()
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_FALLBACK


def test_probe_does_not_use_mkstemp_and_retries_are_bounded():
    """守卫：探针不许退回 ``tempfile.mkstemp``，重试次数必须有上限。

    本机实测踩过的坑：``mkstemp`` 撞 ``PermissionError`` 时用同样会谎报的
    ``os.access(W_OK)`` 判定后 ``continue``，Windows 的 ``os.TMP_MAX`` 是
    2**31-1——ACL 拒绝写入的目录上它一直转，桌宠启动就卡死在那里。
    """
    import ast
    import inspect
    import textwrap

    tree = ast.parse(textwrap.dedent(inspect.getsource(pack_runtime._writable_dir)))
    called = {node.func.attr for node in ast.walk(tree)
              if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    assert "mkstemp" not in called, "探针不许用 tempfile.mkstemp（见 docstring 的坑）"
    assert not hasattr(pack_runtime, "tempfile"), "pack_runtime 不该 import tempfile"
    assert 1 <= pack_runtime._PROBE_ATTEMPTS <= 8


# --------------------------------------------- 3. 两条路径下发现链都找得到已装素材
def test_pack_installed_next_to_the_exe_is_discovered(tmp_path, monkeypatch, isolated):
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()

    root = page.characters_root()
    assert root == base / "characters"
    pack = _make_pack(root, CID, "2.0.0-base-640x360")

    assert pack in catalog.character_pack_dirs(CID)
    assert [r["path"] for r in page.installed_packs()] == [pack]
    assert cp.set_active(pack) is True
    assert catalog.character_pack_active(CID) == pack
    assert catalog.resolve_character_video_dir(CID) == pack


def test_pack_installed_in_fallback_dir_is_discovered(tmp_path, monkeypatch, isolated):
    base = _fake_frozen(monkeypatch, tmp_path / "readonly" / "dsh-pet.exe")
    (base / "characters").write_text("occupied", encoding="utf-8")
    pack_runtime.reset_characters_root_cache()

    root = page.characters_root()
    assert root == catalog.user_characters_dir()
    pack = _make_pack(root, CID, "1.0.0-base-640x360")

    assert pack in catalog.character_pack_dirs(CID)
    assert [r["path"] for r in page.installed_packs()] == [pack]
    assert cp.set_active(pack) is True
    assert catalog.character_pack_active(CID) == pack


def test_old_user_material_in_appdata_still_loads(tmp_path, monkeypatch, isolated):
    """老用户已经装在用户数据目录的素材：写根搬到程序旁边之后仍然照用。"""
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    assert page.characters_root() == base / "characters"

    legacy_root = catalog.user_characters_dir()
    legacy_pack = _make_pack(legacy_root, CID, "1.0.0-base-640x360")
    assert cp.set_active(legacy_pack) is True

    assert catalog.character_pack_active(CID) == legacy_pack
    assert catalog.resolve_character_video_dir(CID) == legacy_pack
    assert legacy_pack in catalog.character_pack_dirs(CID)


def test_old_user_appdata_videos_layout_still_loads(tmp_path, monkeypatch, isolated):
    """更老的布局（``<id>/videos/`` 而不是版本目录）也不能因为换根而失联。"""
    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()

    legacy = catalog.user_characters_dir() / CID / "videos"
    legacy.mkdir(parents=True)
    (legacy / "idle.webm").write_bytes(b"x")

    assert catalog.resolve_character_video_dir(CID) == legacy
    assert CID in catalog.list_available_characters()


# --------------------------- 4. 旧位置的素材仍然列出、仍然能管（写入根只在程序目录）
def test_legacy_material_stays_listed_and_is_tagged(tmp_path, monkeypatch, isolated):
    """用户数据目录里的旧素材：必须**列出来**并标上所在根。

    只改写入根、不认旧根的话，老用户升级后设置页会一片空白——素材还在播，
    界面却说没有，用户只会以为坏了。
    """
    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    assert page.installed_packs() == []

    legacy_root = catalog.user_characters_dir()
    _make_pack(legacy_root, CID, "1.0.0-base-640x360")

    rows = page.installed_packs()
    assert len(rows) == 1, rows
    assert rows[0]["id"] == CID
    assert Path(rows[0]["root"]) == legacy_root
    # 写入根仍然只在程序目录：下载照旧落那边
    assert pack_runtime.characters_root() == tmp_path / "D-drive" / "characters"


def test_install_hint_names_the_real_root(tmp_path, monkeypatch, isolated):
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    text = page.install_location_hint()
    assert str(base / "characters") in text
    assert "程序所在目录" in text

    monkeypatch.setattr(sys, "executable", str(tmp_path / "readonly" / "dsh-pet.exe"))
    (tmp_path / "readonly").mkdir()
    (tmp_path / "readonly" / "characters").write_text("occupied", encoding="utf-8")
    pack_runtime.reset_characters_root_cache()
    text = page.install_location_hint()
    assert str(catalog.user_characters_dir()) in text
    assert "回落" in text, f"换根后的说明必须点明为什么不在程序旁边：{text}"


def test_settings_page_marks_legacy_packs_and_names_the_real_root(
        tmp_path, monkeypatch, isolated):
    """真渲染：写根路径说清 + 旧位置的包出卡片并带「旧位置」徽标。"""
    from PySide6.QtWidgets import QApplication, QLabel

    app = QApplication.instance() or QApplication([])
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    monkeypatch.setenv("PET_PACK_REGISTRY", "https://example.invalid/packs-index.json")
    pack_runtime.reset_characters_root_cache()
    _make_pack(catalog.user_characters_dir(), CID, "1.0.0-base-640x360")

    widget = page.build_content(None)
    try:
        texts = [label.text() for label in widget.findChildren(QLabel)]
        assert any("旧位置" in t for t in texts), texts[:8]
        assert any("1.0.0" in t for t in texts), "旧位置的包必须出卡片"
    finally:
        widget.deleteLater()
        app.processEvents()


def test_settings_page_keeps_both_places_visible_when_both_have_packs(
        tmp_path, monkeypatch, isolated):
    """两处都有包时：两张卡都在，只有旧位置那张带徽标（不许标错）。"""
    from PySide6.QtWidgets import QApplication, QLabel

    app = QApplication.instance() or QApplication([])
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    monkeypatch.setenv("PET_PACK_REGISTRY", "https://example.invalid/packs-index.json")
    pack_runtime.reset_characters_root_cache()
    _make_pack(base / "characters", CID, "2.0.0-base-640x360")
    _make_pack(catalog.user_characters_dir(), CID, "1.0.0-base-640x360")

    widget = page.build_content(None)
    try:
        texts = [label.text() for label in widget.findChildren(QLabel)]
        assert any("2.0.0" in t for t in texts), "写根里的包必须照常出卡片"
        assert any("1.0.0" in t for t in texts), "旧位置的包也要出卡片"
        # 徽标是独立 QLabel（标题里没有版本以外的身份信息），所以按"只有一个
        # 旧位置徽标"来判：两张卡里只有旧位置那张被标。说明行本身也写着「旧位置」，
        # 所以这里只数带 "· 旧位置" 后缀的徽标。
        badges = [t for t in texts if t.endswith("· 旧位置")]
        assert len(badges) == 1, texts[:10]
        assert any("1.0.0" in t for t in texts) and any("2.0.0" in t for t in texts)
    finally:
        widget.deleteLater()
        app.processEvents()


def test_deferred_delete_follows_the_new_root(tmp_path, monkeypatch, isolated):
    """换根之后「下次启动删除」照旧成立：标记在包外，清理只认这一个根。"""
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    root = page.characters_root()
    assert root == base / "characters"
    pack = _make_pack(root, CID, "1.0.0-base-640x360")

    ok, text = page.delete_pack(pack)
    assert ok, text
    marker = pack_runtime.request_path(pack)
    assert marker.is_file()
    assert marker.parent.parent == pack.parent, "标记在 <根>/<id>/.delete-requested/"
    assert marker.parent != pack, "标记不许落进包目录（删一半失败会连标记一起没）"

    assert pack_runtime.cleanup_requested() == [f"{CID}/1.0.0-base-640x360"]
    assert not pack.exists()
    assert not marker.exists()


# ---------------------------------------------- 5. PET_PACK_DIR 仍最高且不探测
def test_pet_pack_dir_still_wins_and_skips_the_probe(tmp_path, monkeypatch, isolated):
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    custom = tmp_path / "custom-root"
    monkeypatch.setenv("PET_PACK_DIR", str(custom))
    pack_runtime.reset_characters_root_cache()

    assert pack_runtime.characters_root() == custom
    assert page.characters_root() == custom
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_ENV
    assert not (base / "characters").exists(), "覆盖路径不许顺带探测/建目录"


# ------------------------------------- 6. 同进程内根不漂（否则素材会分裂到两个根）
def test_root_is_fixed_for_the_process(tmp_path, monkeypatch, isolated):
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    first = pack_runtime.characters_root()
    assert first == base / "characters"

    original = Path.mkdir

    def _deny(self, *args, **kwargs):
        if Path(self) == base / "characters":
            raise PermissionError(13, "拒绝访问。", str(self))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", _deny)
    assert pack_runtime.characters_root() == first, "命中缓存：不再探测，根不漂"
    assert page.characters_root() == first


def test_deferred_delete_also_cleans_the_old_place(tmp_path, monkeypatch, isolated):
    """旧位置的包也能安排删除，并真的在下次启动被清掉。

    写入根换到程序目录以后，待删标记可能落在旧位置里；清理若只跑写入根，
    设置页能安排、启动时没人管，标记就成了黑洞。
    """
    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    legacy_root = catalog.user_characters_dir()
    pack = _make_pack(legacy_root, CID, "1.0.0-base-640x360")

    ok, text = page.delete_pack(pack)
    assert ok, text
    assert pack.is_dir(), "安排删除不许当场删"
    assert [row["id"] for row in page.pending_deletions()] == [CID], (
        "旧位置的待删项必须出现在待删列表里（否则用户看不到也取消不了）")

    removed = pack_runtime.cleanup_requested()   # 启动时的入口：不带 root
    assert f"{CID}/1.0.0-base-640x360" in removed
    assert not pack.exists()


def test_every_enumeration_goes_through_install_roots(tmp_path, monkeypatch, isolated):
    """四个枚举入口都必须真的调用 `pack_runtime.install_roots()`（打桩成哨兵序列）。

    为什么值得一条专门的用例：`install_roots()` 是「写入根 + 老用户留在用户数据目录
    里的旧根」这个集合的**唯一**来源（条目 2.11）。哪个入口自己拼根集合，症状都是
    "包明明在盘上，界面/清理里没有"——升级一次素材就凭空消失，而运行时又看得见
    （发现链走 catalog），用户只会以为坏了。

    判据用**哨兵**而不是"看代码有没有写 install_roots"：把 `install_roots()` 换成只回
    一个临时根，四个入口的结果就必须**跟着哨兵走**——真根里真放了一套包 + 一个待删
    标记，它们在结果里必须一个都不出现；哨兵根里的必须全都出现。这样连"调用了但没
    用返回值"这种假接线也一起咬住。
    """
    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    real_root = pack_runtime.characters_root()
    assert real_root == tmp_path / "D-drive" / "characters"

    # 真根里：一套可列的包 + 一个已安排删除的包（都不许被哨兵化的入口看见）
    _make_pack(real_root, "realonly", "1.0.0-base-640x360")
    real_pending = real_root / "realpending" / "1.0.0-base-640x360"
    real_pending.mkdir(parents=True)
    pack_runtime.request_delete(real_pending)

    sentinel_root = tmp_path / "sentinel-root"
    sentinel_root.mkdir()
    _make_pack(sentinel_root, "sentinel", "2.0.0-base-640x360")
    # 待删的那套只有目录、没有索引（真实形态之一：删到一半的残包），这样它不会混进
    # `installed_packs()` 的断言里——待删列表与已装列表本来就是两件事。
    sentinel_pending = sentinel_root / "sentinelpending" / "2.0.0-base-640x360"
    sentinel_pending.mkdir(parents=True)
    pack_runtime.request_delete(sentinel_pending)

    calls: list[int] = []

    def _sentinel_roots() -> list[Path]:
        calls.append(len(calls))
        return [sentinel_root]

    monkeypatch.setattr(pack_runtime, "install_roots", _sentinel_roots)

    # ① 设置页卡片：installed_packs()
    before = len(calls)
    rows = page.installed_packs()
    assert len(calls) > before, "installed_packs() 没有走 install_roots()"
    assert [row["id"] for row in rows] == ["sentinel"], (
        f"枚举必须只按 install_roots() 给的那一个根走，实际 {[row['id'] for row in rows]}")
    assert all(Path(row["root"]) == sentinel_root for row in rows), (
        "每行带的 root 也必须是哨兵根（界面靠它区分「跟程序放一起的」和旧的）")

    # ② 设置页「已安排删除」：pending_deletions()
    before = len(calls)
    pending = page.pending_deletions()
    assert len(calls) > before, "pending_deletions() 没有走 install_roots()"
    assert [row["id"] for row in pending] == ["sentinelpending"], pending

    # ③ 启动清理的列表侧：pack_runtime.list_requested()
    before = len(calls)
    listed = pack_runtime.list_requested()
    assert len(calls) > before, "list_requested() 没有走 install_roots()"
    assert [row["id"] for row in listed] == ["sentinelpending"], listed

    # ④ 启动清理的删除侧：pack_runtime.cleanup_requested()
    before = len(calls)
    removed = pack_runtime.cleanup_requested()
    assert len(calls) > before, "cleanup_requested() 没有走 install_roots()"
    assert removed == ["sentinelpending/2.0.0-base-640x360"], removed
    assert not sentinel_pending.exists()
    assert real_pending.exists(), (
        "哨兵根之外的待删标记不许被碰：清理的根集合与列表的根集合必须是同一个")


def test_missing_optional_root_does_not_warn_at_startup(tmp_path, monkeypatch, isolated, caplog):
    """发现链里那些**从没被创建过**的候选根，启动清理不该刷 warning。

    实机撞到的现象：部署版启动日志里有一条
    `WARNING 角色根解析失败，跳过待删清理（保留全部标记）: …<变体名>/characters`
    ——那个目录根本不存在（旧变体遗留的候选），没有标记可清是正常状态，不是错误。
    只有"路径存在但解析不出来"才值得 warning。
    """
    import logging

    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    (tmp_path / "D-drive" / "characters").mkdir(parents=True)

    with caplog.at_level(logging.WARNING, logger=pack_runtime.logger.name):
        removed = pack_runtime.cleanup_requested()

    assert removed == []
    assert not [r for r in caplog.records if "角色根解析失败" in r.getMessage()], (
        [r.getMessage() for r in caplog.records])


def test_parts_installed_in_the_old_place_count_as_installed(tmp_path, monkeypatch, isolated):
    """旧位置里装好的分件必须算"已装"，否则下载卡会请用户把 1.4 GB 再下一遍。

    实机现场：设置页「可下载」显示「已装 0/7 个分件 · 共 1419 MB / 一键下载全部」，
    而同一张页面上方刚列出「106 段动画 · 约 1416 MB」。根因是"已装"只查写入根。
    """
    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    legacy_root = catalog.user_characters_dir()
    _make_pack(legacy_root, CID, "1.0.0-base-640x360")
    write_target = page.characters_root() / CID / "1.0.0-base-640x360"

    assert page._installed_part_names(write_target) == set(), "写入根里确实一个分件都没有"
    assert "core" in page._installed_part_names_anywhere(write_target)


def test_action_sound_status_sees_packs_in_the_old_place(tmp_path, monkeypatch, isolated):
    """音效状态同样不能只看写入根：否则页面一边列出素材、一边说"还没有角色包"。"""
    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    _make_pack(catalog.user_characters_dir(), CID, "1.0.0-base-640x360")

    status = page.action_sound_status()
    assert "还没有已安装的角色包" not in status, status


# ------------- 4b. 动作音效段数：设置页那句数字必须与播放器扫同一个配置目录
# 用户会照着那句「动作音效：N 段」排查（``docs/ACTION-SOUND-PACK-CONTRACT.md`` §七
# 的自验步骤就是看这一行）。设置页原先从**角色根**反推配置目录
# （``_data_dir_for(characters_root())``），播放器用的却是 ``Config.dir``
# （``pet/action_sound_wiring.index_for``）——默认安装（素材落在程序目录）时两者
# 不是一个目录：用户按文档把自定义 wav 放进配置目录、播放器真的在放，页面那句
# 却报 0 段，等于让人照着一个假数字排查。
def _player_sound_count(config) -> int:
    """播放器侧看得到的段数：走**真接线** ``action_sound_wiring.index_for``。"""
    from types import SimpleNamespace

    from pet import action_sound_wiring as wiring

    shell = SimpleNamespace(_config=config, _sprite_config=lambda sprite: config)
    return len(wiring.index_for(shell))


def _shown_sound_count(text) -> int:
    """设置页那句话里的 N（用户真正看到的数字）。"""
    found = re.findall(r"(\d+) 段", text)
    assert found, text
    return int(found[-1])


def _install_and_enable(pack_root: Path) -> None:
    pack = _make_pack(pack_root, CID, "1.0.0-base-640x360")
    assert page.enable_pack(pack) is True


def _write_custom_clip(config) -> None:
    """用户按文档放的那一段自定义音效：``<配置目录>/sounds/actions/``。"""
    custom = config.dir / "sounds" / "actions"
    custom.mkdir(parents=True, exist_ok=True)
    (custom / "走路.wav").write_bytes(b"RIFF0000WAVE")


def test_action_sound_count_matches_player_with_program_dir_install(tmp_path, monkeypatch, isolated):
    """素材装在程序目录（默认安装）：页面那句数字 = 播放器看得到的段数。"""
    from pet.config import Config

    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    _install_and_enable(page.characters_root())

    config = Config()
    config.set("character", CID)
    _write_custom_clip(config)

    player = _player_sound_count(config)
    assert player == 1, "播放器只看得到那一段自定义音效（角色包本身没带音效）"
    assert _shown_sound_count(page.action_sound_status()) == player


def test_action_sound_count_matches_player_with_user_data_install(tmp_path, monkeypatch, isolated):
    """素材装在用户数据目录（老用户/回落）：同一句话同样要等于播放器段数。"""
    from pet.config import Config

    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    assert page.characters_root() == tmp_path / "D-drive" / "characters"
    _install_and_enable(catalog.user_characters_dir())

    config = Config()
    config.set("character", CID)
    _write_custom_clip(config)

    player = _player_sound_count(config)
    assert player == 1
    assert _shown_sound_count(page.action_sound_status()) == player


def test_action_sound_status_honours_the_injected_config_dir(tmp_path, monkeypatch, isolated):
    """页面接受对话框注入的配置目录，且**缺省**时也用 ``Config.dir``（同一真源）。"""
    from pet.config import Config

    _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    _install_and_enable(page.characters_root())

    config = Config()
    elsewhere = tmp_path / "somewhere" / "data"
    (elsewhere / "sounds" / "actions").mkdir(parents=True)
    (elsewhere / "sounds" / "actions" / "走路.wav").write_bytes(b"RIFF0000WAVE")

    assert _shown_sound_count(page.action_sound_status(data_dir=elsewhere)) == 1
    # 注入≠默认：真正的配置目录里没有自定义音效，缺省口径必须是 0 段
    assert config.dir != elsewhere
    assert _shown_sound_count(page.action_sound_status()) == 0


# --------------------------------------- 5. 「可下载」区块必须写明素材会下到哪
# 用户反馈原话：「有用户反馈设置页面里下载素材包默认下载到 c 盘而不是桌宠那个
# 安装包里」。目录判定本身已经优先程序目录（本节之前 1–4 节都在钉这件事），但
# **页面上一个字节都没写它会下到哪**：「装到哪」那句话当时只出现在「暂无已安装
# 的角色包」空态里。已经装了素材的老用户（正是提这条反馈的人）打开设置页只看
# 见一排下载按钮，几个 GB 落到哪只能靠猜；装在 Program Files 下（程序目录写不
# 进去 → 回落用户数据目录 = C 盘）的人更要在下完 1.4 GB 之后才发现素材到了 C 盘。
# 所以落地目录必须跟着下载按钮一起显示，回落时还要说清为什么不在程序旁边。
def _registry_doc(cid: str = CID, part: str = "core") -> dict:
    """一条最小合法注册表（形状对齐 ``tests/test_pack_download.py::_registry``）。"""
    return {"schema": 1, "packs": [{
        "id": cid, "name": "深深", "variant": "base", "version": "1.0.0",
        "canvas": [640, 360], "pipeline": "unblend-white-v6",
        "format": "lossless-frame-v1", "app_min": "4.4.0",
        "parts": [{"name": part,
                   "url": "https://cdn.jsdelivr.net/gh/x/y@main/core.zip",
                   "bytes": 100, "sha256": "c" * 64}]}]}


def _registry_entries(doc: dict | None = None):
    """注册表 → 「可下载」区块吃的 ``(pack, part)`` 列表。"""
    from pet import pack_download as pd

    out = []
    for pack in pd.parse_registry(doc or _registry_doc()):
        for part in pack.parts:
            out.append((pack, part))
    return out


def _download_section(monkeypatch):
    """只搭「可下载」区块（不含「已安装」），清单拉取换成不启动的桩以便确定性渲染。"""
    from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(page._RegistryLoader, "start", lambda self: None)
    content = QWidget()
    layout = QVBoxLayout(content)
    section = page._DownloadSection([], layout, content)
    return app, content, section


def _texts(widget) -> list[str]:
    """控件树里的可见文案（标签 + 按钮），按树序——顺序就是用户看到的顺序。"""
    from PySide6.QtWidgets import QLabel, QPushButton, QWidget

    return [child.text() for child in widget.findChildren(QWidget)
            if isinstance(child, (QLabel, QPushButton))]


def test_download_section_names_the_landing_dir_before_the_buttons(
        tmp_path, monkeypatch, isolated):
    """下载按钮之前必须写着真实落地目录（且是程序旁边的那个根）。"""
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()
    assert pack_runtime.characters_root() == base / "characters"

    app, content, section = _download_section(monkeypatch)
    try:
        section._on_loaded(_registry_entries())
        texts = _texts(content)
        landing = [i for i, t in enumerate(texts) if str(base / "characters") in t]
        assert landing, f"下载区必须写明会下到哪: {texts}"
        buttons = [i for i, t in enumerate(texts) if "一键下载全部" in t]
        assert buttons, f"这张卡必须给下载入口: {texts}"
        assert landing[0] < buttons[0], "落地目录必须写在下载按钮之前（下之前就该看见）"
    finally:
        content.deleteLater()
        app.processEvents()


def test_download_section_explains_the_fallback_instead_of_staying_silent(
        tmp_path, monkeypatch, isolated):
    """程序目录写不进去（装在 Program Files）：当场说清会落 C 盘、为什么落那边。"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "readonly" / "dsh-pet.exe"))
    (tmp_path / "readonly").mkdir()
    (tmp_path / "readonly" / "characters").write_text("occupied", encoding="utf-8")
    pack_runtime.reset_characters_root_cache()
    assert pack_runtime.characters_root_source() == pack_runtime.ROOT_SOURCE_FALLBACK

    app, content, section = _download_section(monkeypatch)
    try:
        section._on_loaded(_registry_entries())
        texts = _texts(content)
        assert any(str(catalog.user_characters_dir()) in t for t in texts), texts
        assert any("回落" in t for t in texts), f"回落必须说清原因: {texts}"
    finally:
        content.deleteLater()
        app.processEvents()


def test_download_section_names_the_landing_dir_when_the_registry_is_down(
        tmp_path, monkeypatch, isolated):
    """清单拉不到时同样要写：那时用户走的是「从本地文件安装」，落点更要知道。"""
    base = _fake_frozen(monkeypatch, tmp_path / "D-drive" / "dsh-pet.exe")
    pack_runtime.reset_characters_root_cache()

    app, content, section = _download_section(monkeypatch)
    try:
        section._on_failed("boom")
        texts = _texts(content)
        assert any(str(base / "characters") in t for t in texts), texts
        assert any("从本地文件安装" in t for t in texts), "离线入口不能被这条改动挤掉"
    finally:
        content.deleteLater()
        app.processEvents()
