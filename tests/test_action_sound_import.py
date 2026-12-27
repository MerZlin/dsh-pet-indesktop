# -*- coding: utf-8 -*-
"""动作音效包**导入**的回归（issue #344b）。

口径（``docs/ACTION-SOUND-PACK-CONTRACT.md`` §二/§九）：用户在设置页选一个**目录**
或 **zip**，包被复制进**用户自定义覆盖层** ``<配置目录>/sounds/actions/``（三层里
优先级最高的那一层，不需要重打角色包），并在同目录的 ``manifest.json`` 里登记
「哪一段 → 哪一个文件」。

本文件钉住四件事：

1. 目录与 zip 两种来源都能装进自定义层，且 ``manifest.json`` 里**每段都有映射**
   （导入后的索引不依赖"文件名猜段名"这一层巧合）；
2. 导入**不删不改**用户已有文件：只复制、只合并映射，已有映射逐字保留；
3. 导入结果**可核对**：段名 / 来源两列在 ``ImportResult.report()`` 里读得出来，
   且写出的清单就是运行时读的那两个键（``schema`` + ``mappings``）；
   旧文件里那份 ``pack{id,version}`` 按未知顶层键**惰性忽略**，不需要迁移；
4. 失败必须说清哪一条不合格（见 ``tests/test_action_sound_reject.py``），且
   ``dry_run`` 一个字节都不写。

素材全部是临时目录里现写的最小合法 WAV 头（44 字节 RIFF + 0 帧），**不构成任何
随包音效素材**。
"""
from __future__ import annotations

import json
import os
import struct
from pathlib import Path

import pytest


def _wav(path: Path, frames: int = 0) -> Path:
    """写一个最小合法 PCM16 WAV（默认 0 帧，只验证"找到并交给播放出口"）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = b"\x00\x00" * frames
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    path.write_bytes(header + data)
    return path


def _pack_dir(tmp_path: Path, name: str = "pack") -> Path:
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    return d


# ------------------------------------------------------------------ 目录导入
def test_import_directory_copies_wavs_and_records_every_mapping(tmp_path):
    """目录导入：wav 复制进自定义层，且**每段都写成显式映射**（含同名兜底那种）。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    _wav(src / "待机呼吸休闲.wav", frames=8)
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert result.imported and not result.rejected
    target = data_dir / "sounds" / "actions"
    assert (target / "涮火锅.wav").is_file()
    assert (target / "待机呼吸休闲.wav").is_file()
    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == 1
    assert manifest["mappings"] == {"涮火锅": "涮火锅.wav", "待机呼吸休闲": "待机呼吸休闲.wav"}


def test_import_directory_lands_in_the_custom_layer_the_runtime_reads(tmp_path):
    """导入的东西必须**真的被运行时索引看见**（导入与扫描不是两套口径）。"""
    from pet import action_sound as a
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    data_dir = tmp_path / "data"
    sp.import_sound_pack(src, data_dir)

    pack = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    index = a.load_sound_index(pack, data_dir)
    entry = index.entries["涮火锅"]
    assert entry.source == "custom"
    assert entry.path == data_dir / "sounds" / "actions" / "涮火锅.wav"


# ------------------------------------------------------------------ zip 导入
def test_import_zip_with_explicit_mapping(tmp_path):
    """zip 里的 ``manifest.json`` 显式映射生效：段名与文件名可以不同。"""
    import zipfile

    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "huoguo.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": 1,
        "mappings": {"涮火锅": "huoguo.wav"},
        "pack": {"id": "demo-pack", "version": "1.2.0"},
    }, ensure_ascii=False), encoding="utf-8")
    archive = tmp_path / "demo.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        for child in src.iterdir():
            zf.write(child, child.name)

    data_dir = tmp_path / "data"
    result = sp.import_sound_pack(archive, data_dir)

    assert [s.clip for s in result.imported] == ["涮火锅"]
    assert result.imported[0].origin == "manifest"
    manifest = json.loads(
        (data_dir / "sounds" / "actions" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["mappings"]["涮火锅"] == "huoguo.wav"


def test_import_zip_refuses_traversal_entries(tmp_path):
    """zip 里带 ``../`` 的条目必须被点名拒绝，绝不落到父目录。"""
    import zipfile

    from pet import action_sound_pack as sp

    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../逃出去.wav", b"RIFF")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(archive, data_dir)

    assert not result.imported
    assert any("路径越界" in item.reason for item in result.rejected)
    assert not (tmp_path / "逃出去.wav").exists()


# ------------------------------------------------------- 保留用户已有内容
def test_import_keeps_existing_mappings_and_files(tmp_path):
    """重导入只**合并**：用户手写的映射与文件一个都不能被冲掉。"""
    from pet import action_sound_pack as sp

    data_dir = tmp_path / "data"
    target = data_dir / "sounds" / "actions"
    _wav(target / "手写.wav")
    (target / "manifest.json").write_text(json.dumps({
        "schema": 1, "mappings": {"我的手写段": "手写.wav"},
    }, ensure_ascii=False), encoding="utf-8")

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    result = sp.import_sound_pack(src, data_dir)

    manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["mappings"]["我的手写段"] == "手写.wav"
    assert manifest["mappings"]["涮火锅"] == "涮火锅.wav"
    assert (target / "手写.wav").is_file()
    assert result.replaced == ()


def test_reimport_replaces_same_file_and_reports_it(tmp_path):
    """同名文件重导 = 覆盖内容，并在结果里点明"替换了哪几段"。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav", frames=4)
    data_dir = tmp_path / "data"
    sp.import_sound_pack(src, data_dir)

    _wav(src / "涮火锅.wav", frames=9)
    result = sp.import_sound_pack(src, data_dir)

    assert result.replaced == ("涮火锅",)
    assert (data_dir / "sounds" / "actions" / "涮火锅.wav").stat().st_size > 44


def test_import_refuses_when_existing_manifest_is_unreadable(tmp_path):
    """已有 manifest 读不开时**不许**覆盖（那等于把用户的段名映射删了）。"""
    from pet import action_sound_pack as sp

    data_dir = tmp_path / "data"
    target = data_dir / "sounds" / "actions"
    target.mkdir(parents=True)
    broken = target / "manifest.json"
    broken.write_text("{ 这不是 JSON", encoding="utf-8")
    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")

    result = sp.import_sound_pack(src, data_dir)

    assert not result.imported
    assert any("manifest" in item.reason for item in result.rejected)
    assert broken.read_text(encoding="utf-8") == "{ 这不是 JSON"
    assert not (target / "涮火锅.wav").exists()


# ------------------------------------------------------------------ dry run
def test_dry_run_writes_nothing(tmp_path):
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir, dry_run=True)

    assert [s.clip for s in result.imported] == ["涮火锅"]
    assert result.written is False
    assert not (data_dir / "sounds" / "actions").exists()


# -------------------------------------------------------- 可核对：段 / 来源
def test_result_is_auditable_with_source(tmp_path):
    """导入结果自带"哪些段、从哪一层来的"——报告里这两列不许是猜的。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": 1, "mappings": {}, "pack": {"id": "shenshen-sfx", "version": "0.1.0"},
    }), encoding="utf-8")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)
    text = result.report()

    assert "涮火锅" in text
    assert "自定义覆盖" in text
    assert str(data_dir) in text


def test_import_keeps_the_manifest_readable_for_the_runtime(tmp_path):
    """写出的清单能被运行时原样读回来（导入与扫描不是两套口径）。"""
    from pet import action_sound as a
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "huoguo.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": 1, "mappings": {"涮火锅": "huoguo.wav"},
    }, ensure_ascii=False), encoding="utf-8")
    data_dir = tmp_path / "data"

    sp.import_sound_pack(src, data_dir)
    index = a.load_sound_index(tmp_path / "nowhere", data_dir)

    assert index.path_for("涮火锅") == data_dir / "sounds" / "actions" / "huoguo.wav"
    assert index.problems == ()


@pytest.mark.parametrize("bad_schema", [None, 2, "1"])
def test_import_rejects_manifest_with_wrong_schema(tmp_path, bad_schema):
    """schema 不是 1：整份 manifest 不合格（明说原因），但仍按段名兜底导入。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "涮火锅.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": bad_schema, "mappings": {"涮火锅": "涮火锅.wav"},
    }, ensure_ascii=False), encoding="utf-8")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert any("schema" in item.reason for item in result.rejected)
    assert [s.clip for s in result.imported] == ["涮火锅"]
    assert result.imported[0].origin == "same-name"


# --------------------------------------- 旧 metadata 惰性忽略（不造迁移框架）
def test_manifest_with_historical_pack_block_is_ignored_lazily(tmp_path):
    """旧文件里那份 ``pack{id,version}``（本版不再写、也不再读）当未知字段忽略。

    口径：读旧带 ``pack`` 的文件**不许**让普通音效崩——``action_sound._load_manifest``
    只认 ``schema`` + ``mappings``，多一个顶层键既不降级，也不需要迁移。
    """
    from pet import action_sound as a

    data_dir = tmp_path / "data"
    custom = data_dir / "sounds" / "actions"
    _wav(custom / "涮火锅.wav")
    (custom / a.MANIFEST_NAME).write_text(json.dumps({
        "schema": 1,
        "mappings": {"涮火锅": "涮火锅.wav"},
        "pack": {"id": "demo-pack", "version": "1.2.0", "imported_at": 1_700_000_000.0},
    }, ensure_ascii=False), encoding="utf-8")

    index = a.load_sound_index(tmp_path / "nowhere", data_dir)

    assert index.path_for("涮火锅") == custom / "涮火锅.wav"
    assert index.problems == ()


def test_import_writes_only_the_format_the_runtime_reads(tmp_path):
    """导入只写 ``schema`` + ``mappings``：不再把来源包身份抄进用户清单。"""
    from pet import action_sound_pack as sp

    src = _pack_dir(tmp_path)
    _wav(src / "huoguo.wav")
    (src / "manifest.json").write_text(json.dumps({
        "schema": 1,
        "mappings": {"涮火锅": "huoguo.wav"},
        "pack": {"id": "demo-pack", "version": "1.2.0"},
    }, ensure_ascii=False), encoding="utf-8")
    data_dir = tmp_path / "data"

    result = sp.import_sound_pack(src, data_dir)

    assert [s.clip for s in result.imported] == ["涮火锅"]
    manifest = json.loads(
        (data_dir / "sounds" / "actions" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest == {"schema": 1, "mappings": {"涮火锅": "huoguo.wav"}}


# ------------------------------------------------- 导入 → 运行时热加载（不重启）
def test_flat_manifest_mappings_do_not_multiply_the_periodic_stamp(tmp_path):
    """导入把每段写成**扁平**显式映射，不许因此把 5 秒一次的变更戳涨成 N 次 stat。

    背景（``pet/action_sound._installed_sounds`` 的既有结论）：一份 106 段的清单如果
    每段都进变更戳，5 秒一次的开销就从 5 次 ``stat`` 涨到 111 次。而**扁平**目标
    （直接落在 ``sounds/`` 或 ``sounds/actions/`` 里）的新增/改名/删除本来就会改那两
    个目录的 ``mtime``——目录已经在戳里了，再逐条盯文件是白付钱。子目录里的目标才
    需要单独盯（顶层目录的 mtime 看不见子目录里的新增）。
    """
    from pet import action_sound as a
    from pet import action_sound_pack as sp

    data_dir = tmp_path / "data"
    src = _pack_dir(tmp_path, "src")
    for i in range(12):
        _wav(src / f"段{i:02d}.wav")
    sp.import_sound_pack(src, data_dir)

    nowhere = tmp_path / "nowhere"
    index = a.load_sound_index(nowhere, data_dir)
    assert len(index) == 12
    assert len(index.sources) == 5, index.sources      # 目录+清单两处（含 character.json）

    # 行为不变：往目录里补一个新 wav，变更戳必须变（否则热加载就瞎了）
    before = a.ActionSoundPlayer._stamp(index)
    actions_dir = data_dir / "sounds" / "actions"
    _wav(actions_dir / "新补的段.wav")
    # NTFS 目录 mtime 粒度下补写文件可能落在同一戳：显式推进目录 mtime，消除文件系统时间分辨率竞态
    st = actions_dir.stat()
    os.utime(actions_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert a.ActionSoundPlayer._stamp(index) != before


def test_nested_mapping_targets_are_still_watched(tmp_path):
    """收紧口径不能过头：子目录里的映射目标仍然要单独盯（P2-02 那个洞）。"""
    from pet import action_sound as a

    data_dir = tmp_path / "data"
    custom = data_dir / "sounds" / "actions"
    (custom / "sub").mkdir(parents=True)
    (custom / a.MANIFEST_NAME).write_text(json.dumps({
        "schema": 1, "mappings": {"涮火锅": "sub/涮火锅.wav"},
    }, ensure_ascii=False), encoding="utf-8")

    sources = a.load_sound_index(tmp_path / "nowhere", data_dir).sources

    assert custom / "sub" / "涮火锅.wav" in sources
    assert custom / "sub" in sources


def test_imported_pack_goes_live_without_restart_after_ttl(tmp_path):
    """**端到端**：真播放器 + 真导入，TTL 到了自己看见新素材（不重启、不调 refresh）。

    这条是"导入"与"运行时"之间的唯一连接：导入只写文件，播放器的索引靠
    ``INDEX_TTL_S`` 自保鲜。若把保鲜期去掉，用户会听到"导入了、也显示 N 段，
    但桌宠到重启前都不响"。
    """
    from pet import action_sound as a
    from pet import action_sound_pack as sp

    pack = tmp_path / "chars" / "shenshen" / "2.0.0-base-640x360"
    pack.mkdir(parents=True)
    data_dir = tmp_path / "data"
    clock = {"now": 100.0}
    player = a.ActionSoundPlayer(
        config={"action_sound_enabled": True, "action_sound_volume": 0.7},
        index_for=lambda sprite=None: a.load_sound_index(pack, data_dir),
        play=lambda path, volume: True,
    )
    player._clock = lambda: clock["now"]
    sprite = object()

    assert len(player.index(sprite)) == 0        # 导入前：空态

    src = _pack_dir(tmp_path, "src")
    _wav(src / "涮火锅.wav")
    sp.import_sound_pack(src, data_dir)

    assert len(player.index(sprite)) == 0        # TTL 内仍吃缓存（起播路径不打盘的代价）

    clock["now"] += a.INDEX_TTL_S + 0.1            # 过了保鲜期：比一次变更戳就发现
    assert len(player.index(sprite)) == 1
    assert player.index(object()).path_for("涮火锅") == (
        data_dir / "sounds" / "actions" / "涮火锅.wav")
