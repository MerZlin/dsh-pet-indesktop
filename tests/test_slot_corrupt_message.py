# -*- coding: utf-8 -*-
"""issue #364：坏槽档案的报错必须是「能照做的一句话」，不是 dataclass repr。

报告者的启动失败对话框里只有一行 ``slot-0: SlotSnapshot(corrupt, slot=0, gen=None)``：
没说清哪个文件坏了、也没说怎么恢复，还漏了两层内部结构（``SlotSnapshot.__str__``
的 repr + ``_build_slot_sprite`` 的 ``slot-N:`` 前缀）。同一次事故在 AppShell 那侧
早就有降级口径（降级该槽 + 含路径的诊断），spawn 这侧却把 repr 端给用户。

本片只改**呈现与诊断**，不动任何恢复语义，三条硬约束逐条钉住：

1. 用户可见文本里不许出现 ``SlotSnapshot(`` / ``gen=`` / ``corrupt,`` 这类内部 repr；
2. 必须点名槽位、该槽档案路径与恢复方式；
3. 坏档案**一个字节都不改**（不自动修复、不写备份、不碰活跃集合）；
4. 非 ok 的快照/写结果照旧**中止**（异常继续往上抛，不许静默跳过这一只）。

纪律：offscreen；真 OverlayShell + 假屏；同步直调，不 sleep。
"""
from __future__ import annotations

import json
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

import tests.test_overlay_spawn as spawn_mod
from pet import pet_profiles
from pet.config import APP_DIR_NAME

app = QApplication.instance() or QApplication([])

#: 用户可见文本里绝不许出现的内部结构片段（issue #364 原文就是第一条）。
_INTERNAL_MARKERS = ("SlotSnapshot(", "gen=", "corrupt,")


def _config_dir(base):
    return base / APP_DIR_NAME


def _prepare(base, *, corrupt_profile: bool) -> dict:
    """造一份坏槽 0 现场：``slot0`` 在活跃集合里，档案或代次侧车有一条坏掉。

    返回写入前的字节快照，供后面逐字节比对（"一个字节都没被改"是硬约束）。
    """
    config_dir = _config_dir(base)
    config_dir.mkdir(parents=True, exist_ok=True)
    profile = pet_profiles.slot_profile_path(config_dir, 0)
    profile.write_bytes(b'{"version": 4, "rx": 0.5')
    if not corrupt_profile:
        # 档案本身完好，坏的是代次侧车：这条才是报告者的现场（迁移放行 → spawn 读到
        # 不可信代次 → 启动对话框里出现 repr）。
        profile.write_bytes(b'{"version": 4, "rx": 0.5, "ry": 0.5}')
        generation = pet_profiles.generation_path(config_dir)
        generation.write_bytes(b'{"version": 1, "generations": {')
    else:
        generation = None
    assert pet_profiles.save_active_set(config_dir, (0,)).ok, "前提：把 slot0 写进活跃集合"
    return {
        "config_dir": config_dir,
        "profile": profile,
        "profile_bytes": profile.read_bytes(),
        "generation": generation,
        "generation_bytes": generation.read_bytes() if generation is not None else None,
    }


def _assert_actionable(text: str, expected_path, *, expect_recovery_file_hint: bool = True):
    """一句话验收：不含内部 repr + 点名槽位/文件/恢复方式。"""
    for marker in _INTERNAL_MARKERS:
        assert marker not in text, f"用户可见文本泄漏内部 repr（{marker}）：{text!r}"
    assert "slot-0" in text or "slot-1" in text, f"必须点名是哪个槽坏了：{text!r}"
    if expect_recovery_file_hint:
        assert str(expected_path) in text, f"必须给出出事的那个文件路径：{text!r}"
    assert "重启" in text, f"必须给出可照做的恢复方式：{text!r}"
    assert "修好" in text or "移走" in text, f"恢复方式必须能照做：{text!r}"
    assert "未被改写" in text, f"必须说明原文件没被程序改动：{text!r}"


def _assert_files_untouched(site):
    """坏档案一个字节都没被改，也没在它旁边留下任何"自动修复"产物。"""
    profile = site["profile"]
    assert profile.read_bytes() == site["profile_bytes"], "坏档案被改写了（红线）"
    if site["generation"] is not None:
        assert site["generation"].read_bytes() == site["generation_bytes"], \
            "代次侧车被改写了（红线）"
    leftovers = sorted(p.name for p in site["config_dir"].iterdir()
                       if ".corrupt-" in p.name or p.suffix == ".bak")
    assert not leftovers, f"不许自动修复/备份坏档案，却出现了：{leftovers}"


def test_corrupt_slot_reports_path_not_repr_on_startup(tmp_path):
    """报告者现场：代次侧车坏了 → 构造期 spawn 读不到可信快照 → 启动报错。

    这是 ``AppShell.start()`` 里 ``_show_startup_error(str(exc))`` 直接贴给用户的那句话，
    所以必须自己就是一句人话（槽号 + 文件 + 恢复方式），而不是 ``SlotSnapshot(...)``。
    """
    site = _prepare(tmp_path, corrupt_profile=False)

    with pytest.raises(RuntimeError) as info:
        spawn_mod._make_persistent_shell(tmp_path)

    _assert_actionable(str(info.value), site["profile"])
    _assert_files_untouched(site)


def test_corrupt_slot_profile_spawn_bubble_reports_path_not_repr(tmp_path):
    """用户点「生成 / 恢复」：气泡里同样只有人话（该路径是当时唯一的可见反馈）。"""
    site = _prepare(tmp_path, corrupt_profile=True)
    shell, _made = spawn_mod._make_persistent_shell(tmp_path)
    said: list[str] = []
    shell.show_bubble = lambda text, **kwargs: said.append(str(text)) or True
    try:
        shell.spawn_pet()
    finally:
        shell._delete_runtime_marker()

    assert said, "生成失败必须有可见反馈（B01：不许点了没反应）"
    text = "\n".join(said)
    _assert_actionable(text, site["profile"])
    assert shell._all_sprites() == [], "失败不许留半只 sprite"
    _assert_files_untouched(site)


def test_corrupt_slot_still_aborts_instead_of_skipping(tmp_path, monkeypatch):
    """非 ok 状态照旧**中止**：本片只改措辞，不许把中止悄悄降级成"跳过这一只"。"""
    site = _prepare(tmp_path, corrupt_profile=True)
    shell, _made = spawn_mod._make_persistent_shell(tmp_path)

    def _timeout(config_dir, slot, **kwargs):
        return pet_profiles.SlotSnapshot(slot=int(slot), status="lock-timeout",
                                         reason="配置目录锁超时")

    monkeypatch.setattr(pet_profiles, "read_slot_snapshot", _timeout)
    try:
        with pytest.raises(RuntimeError) as info:
            shell._build_slot_sprite(0)
    finally:
        shell._delete_runtime_marker()

    text = str(info.value)
    _assert_actionable(text, site["profile"])
    assert "锁超时" in text, f"原因要如实带出来（可诊断性）：{text!r}"
    _assert_files_untouched(site)


def test_every_failure_site_speaks_the_same_language(tmp_path, monkeypatch):
    """四处抛出点（两份快照 + 两份写结果）必须同一句话：漏一处就还是 repr。

    ``_build_slot_sprite`` 里除了"读快照"还有三条中止：播种写档案、推进代次、
    推进后再读一次快照。它们返回的都是 dataclass（``ProfileResult`` / ``SlotSnapshot``），
    旧代码一律 ``f"slot-{slot}: {state}"`` —— 只要漏改一处，用户仍会看到 repr。
    """
    site = _prepare(tmp_path, corrupt_profile=True)  # 只为拿到干净的 config_dir
    shell, _made = spawn_mod._make_persistent_shell(tmp_path)
    config_dir = site["config_dir"]
    profile1 = pet_profiles.slot_profile_path(config_dir, 1)
    generation = pet_profiles.generation_path(config_dir)
    real = (pet_profiles.write_profile_settings, pet_profiles.begin_slot_generation,
            pet_profiles.read_slot_snapshot)
    try:
        # ① 播种写档案失败
        monkeypatch.setattr(
            pet_profiles, "write_profile_settings",
            lambda *a, **k: pet_profiles.ProfileResult(
                status="write-failed", reason="档案写入失败", path=profile1))
        with pytest.raises(RuntimeError) as info:
            shell._build_slot_sprite(1)
        _assert_actionable(str(info.value), profile1)
        monkeypatch.setattr(pet_profiles, "write_profile_settings", real[0])

        # ② 推进代次失败（该结果的 path 是**代次侧车**，诊断要跟着它走）
        monkeypatch.setattr(
            pet_profiles, "begin_slot_generation",
            lambda *a, **k: pet_profiles.ProfileResult(
                status="refused-corrupt", reason="代次文件不可信：拒绝覆盖", path=generation))
        with pytest.raises(RuntimeError) as info:
            shell._build_slot_sprite(1)
        _assert_actionable(str(info.value), generation)
        monkeypatch.setattr(pet_profiles, "begin_slot_generation", real[1])

        # ③ 推进之后的重读：第一拍 ok、第二拍不可信（竞态窗口里的坏档案）
        calls = {"n": 0}

        def _second_read_fails(config_dir_, slot, **kwargs):
            calls["n"] += 1
            status = "ok" if calls["n"] % 2 else "corrupt"
            return pet_profiles.SlotSnapshot(
                slot=int(slot), status=status, reason="档案不可信（corrupt）",
                profile=pet_profiles.read_slot_profile(config_dir_, slot))

        monkeypatch.setattr(pet_profiles, "read_slot_snapshot", _second_read_fails)
        with pytest.raises(RuntimeError) as info:
            shell._build_slot_sprite(1)
        _assert_actionable(str(info.value), profile1)
    finally:
        for name, func in zip(("write_profile_settings", "begin_slot_generation",
                               "read_slot_snapshot"), real):
            monkeypatch.setattr(pet_profiles, name, func)
        shell._delete_runtime_marker()


def test_non_slot_only_migration_still_aborts_startup(tmp_path, monkeypatch):
    """(d) 守卫：涉及全局面的迁移失败仍照旧中止启动（本片没放宽任何一条）。

    issue #455：``_show_startup_error("dsh-pet-standalone", str(exc))`` 贴给用户的就是
    这句话，所以它必须自己点名坏掉的全局配置、说明"不会自动覆盖"并给出出口——
    但**中止**这条语义一个字都没放宽（异常照旧抛出，坏文件照旧不动）。
    """
    site = _prepare(tmp_path, corrupt_profile=True)
    real = pet_profiles.migrate_slot0_profile

    def _source_corrupt(config_dir, **kwargs):
        return pet_profiles.Slot0Migration(
            status="source-corrupt", reason="全局配置读取状态 corrupt：不写目标",
            profile_path=pet_profiles.slot_profile_path(config_dir, 0),
            source_path=pet_profiles.global_config_path(config_dir))

    monkeypatch.setattr(pet_profiles, "migrate_slot0_profile", _source_corrupt)
    try:
        with pytest.raises(RuntimeError) as info:
            spawn_mod._make_persistent_shell(tmp_path)
    finally:
        monkeypatch.setattr(pet_profiles, "migrate_slot0_profile", real)

    text = str(info.value)
    assert "Slot0Migration(" not in text, f"启动失败框里不许出现内部 repr：{text!r}"
    assert str(pet_profiles.global_config_path(site["config_dir"])) in text, \
        f"必须点名坏掉的那份全局配置：{text!r}"
    assert "不会自动覆盖" in text, f"必须说明程序不会自动覆盖它：{text!r}"
    assert "重启" in text, f"必须给出可照做的恢复方式：{text!r}"
    _assert_files_untouched(site)


def test_app_shell_startup_speaks_the_same_message_in_both_build_variants(tmp_path):
    """Chat / No-Chat 共用同一个 ``AppShell`` 启动点：同一次事故必须同一句话。

    issue #455 报的是"有 Chat 的构建起不来、没有 Chat 的构建正常"——那个差异本片不解释
    （缺现场）。这里钉住我们能负责的那一半：两个变体的启动点都**中止**，而且给用户的
    文本逐字相同（去掉各自的配置目录后比较）、且都是能照做的那句。
    """
    from pet.app import AppShell
    from pet.config import Config

    texts = []
    for enable_chat in (True, False):
        cfg = Config(str(tmp_path / ("chat" if enable_chat else "nochat")))
        cfg.dir.mkdir(parents=True, exist_ok=True)
        source = pet_profiles.global_config_path(cfg.dir)
        source.write_text('{"version": 4, "scale": 0.8', encoding="utf-8")
        before = source.read_bytes()
        with pytest.raises(RuntimeError) as info:
            AppShell(app, cfg, enable_chat=enable_chat)
        text = str(info.value)
        assert str(source) in text, f"必须点名坏掉的那份全局配置：{text!r}"
        assert "Slot0Migration(" not in text, f"启动失败框里不许出现内部 repr：{text!r}"
        assert source.read_bytes() == before, "坏 config.json 被改写了（红线）"
        texts.append(text.replace(str(cfg.dir), "<DIR>"))

    assert texts[0] == texts[1], (
        "Chat / No-Chat 两个变体给了不同的话：\n%s\n---\n%s" % (texts[0], texts[1]))


def _migration_refusing_site(base):
    """造一份**启动与保存两条路径都真能撞上**的迁移失败现场：备份路径已被别的文件占住。

    刻意不用"全局配置损坏"：那一条在 ``Config.save()`` 锁内重读那一步就被
    ``拒绝覆盖不可信配置`` 拦下了，根本走不到 slot0 迁移分支，拿它测保存路径只会测到
    另一件事。``backup-invalid`` 才是两边同源的同一次事故——源里有要迁的每宠键、
    规范备份路径上有一份不是迁移前全局配置的文件，程序既不覆盖它也不继续。
    """
    config_dir = base / APP_DIR_NAME
    config_dir.mkdir(parents=True, exist_ok=True)
    source = pet_profiles.global_config_path(config_dir)
    source.write_text(json.dumps({"version": 4, "scale": 0.8, "character": "cat"},
                                 ensure_ascii=False), encoding="utf-8")
    occupied = source.with_name(source.name + pet_profiles.PROFILE_MIGRATION_BACKUP_SUFFIX)
    occupied.write_text(json.dumps({"version": 1}), encoding="utf-8")
    return config_dir, source, occupied


def test_settings_save_speaks_the_same_message_as_startup(tmp_path, caplog):
    """issue #455 收尾：**保存**路径与**启动**路径对同一次事故必须同一句话。

    ``Config.save()`` 在"全局身份首次保存、slot0 档案还没建"时自己跑一次 slot0 迁移，
    原先抛的是 ``JsonStateError(str(migration))``——同一次事故，启动对话框里贴的是人话、
    保存路径的异常与日志里却是 ``Slot0Migration(...)`` 的 repr。现在三处同一份措辞
    （``Slot0Migration.user_message()``），内部 status/reason 仍完整留在日志里。

    保存失败**没有**被放宽：``save()`` 照旧返回 False，config.json 与占住备份路径的那份
    文件逐字节不变，也没有凭空建出 slot0 档案（不覆盖、不自动迁移）。
    """
    from pet.app import AppShell
    from pet.config import Config

    startup_dir, _, _ = _migration_refusing_site(tmp_path / "startup")
    with pytest.raises(RuntimeError) as info:
        AppShell(app, Config(str(tmp_path / "startup"), instance_id=""), enable_chat=False)
    startup_text = str(info.value)
    assert "Slot0Migration(" not in startup_text, \
        f"启动失败框里不许出现内部 repr：{startup_text!r}"

    save_dir, source, occupied = _migration_refusing_site(tmp_path / "save")
    before = (source.read_bytes(), occupied.read_bytes())
    save_cfg = Config(str(tmp_path / "save"), instance_id="")
    caplog.clear()
    with caplog.at_level("WARNING"):
        assert not save_cfg.save(), "保存失败不许被放宽成成功"
    logged = caplog.text

    assert (startup_text.replace(str(startup_dir), "<DIR>")
            in logged.replace(str(save_dir), "<DIR>")), (
        "保存路径给的不是启动路径那句话：\n启动：%r\n日志：%r" % (startup_text, logged))
    internal = pet_profiles.migrate_slot0_profile(save_dir)
    assert internal.status == "backup-invalid", internal
    assert internal.status in logged and internal.reason in logged, (
        f"日志里必须留着内部说法（status/reason），不能只剩人话：{logged!r}")

    assert (source.read_bytes(), occupied.read_bytes()) == before, \
        "保存失败路径改写了文件（红线）"
    assert not pet_profiles.slot_profile_path(save_dir, 0).exists(), \
        "保存失败路径不许自动建 slot0 档案"


def test_empty_reason_falls_back_to_status(tmp_path):
    """边界：写结果的 ``reason`` 为空（如 ``reset-pending``）时，"原因"不许是空白。"""
    shell, _made = spawn_mod._make_persistent_shell(tmp_path)  # 正常现场，slot0 已建
    config_dir = _config_dir(tmp_path)
    generation = pet_profiles.generation_path(config_dir)
    document = json.loads(generation.read_text(encoding="utf-8"))
    document["pending_resets"] = [1]
    generation.write_text(json.dumps(document), encoding="utf-8")
    profile1 = pet_profiles.slot_profile_path(config_dir, 1)
    try:
        with pytest.raises(RuntimeError) as info:
            shell._build_slot_sprite(1)
    finally:
        shell._delete_runtime_marker()

    text = str(info.value)
    _assert_actionable(text, profile1)
    assert "原因：reset-pending" in text, f"reason 为空时必须回落 status：{text!r}"
