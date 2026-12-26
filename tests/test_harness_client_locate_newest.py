# -*- coding: utf-8 -*-
"""`pet-harness` 二进制定位：开发树里有多份时，先看**构建槽**，同槽内取**最新**。

第一条是踩出来的：本机留着一份旧 `target/release/pet-harness.exe`，刚 `cargo build` 出来的
debug 就在旁边；定位规则固定先看 release，于是十来条真 stdio 用例跑的是**旧二进制**并全红，
换成新 debug 全绿（`rewind.*` 在旧 release 里根本不存在）。

第二条也是踩出来的（2026-11-24）：打包流水线用 `CARGO_TARGET_DIR=<harness>/target/package`
出 `target/package/release/pet-harness.exe`（带 lane 修复、过清单校验），而旁边还躺着一天前
随手 `cargo build` 的 `target/debug`。定位器当时**根本没看 `target/package`**，于是包构建成功、
产品测试却仍然选中旧 debug，真 retain UI 用例写库失败。

所以判据有两条：**打包槽（`target/package/{release,debug}`）里的产物压过普通 `target/` 下的
开发件**——前者是要随包发的那一份，后者是随手敲出来的；同一槽内仍然按 `mtime` 取最新。
打包形态（`_MEIPASS/bin`）仍然优先，环境变量 `PET_HARNESS_BIN` 仍然绝对覆盖。
"""

from __future__ import annotations

import os
import time

import pytest

from pet.harness_client import locate


def _touch(path, *, newer: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"stub")
    path.chmod(0o755)
    now = time.time()
    stamp = now if newer else now - 3600
    os.utime(path, (stamp, stamp))


def _bump(path, *, seconds: float) -> None:
    """把 mtime 再往前推一点（"还更新"要能断言成严格大于）。"""
    stamp = time.time() + seconds
    os.utime(path, (stamp, stamp))


def _pin_fake_repo(tmp_path, monkeypatch):
    """把祖先扫描钉在一个空假 repo 上，测试只看自己摆出来的构建槽。

    真机上也有一份 `target/package/release`（打包槽，优先级最高），不隔离的话这里比的是
    本机开发树，测的就不再是规则本身了。
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(locate, "REPO_ROOT", repo)
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    # Explicitly isolate candidate discovery from the real D: worktrees.
    monkeypatch.setenv(locate.ENV_DEV_TARGETS, str(repo))
    monkeypatch.delenv(locate.ENV_BIN, raising=False)
    return repo


def test_the_newest_dev_binary_wins_over_the_fixed_release_preference(tmp_path, monkeypatch):
    monkeypatch.setattr(locate, "REPO_ROOT", tmp_path / "elsewhere")
    name = locate.binary_name()
    release = tmp_path / "target" / "release" / name
    debug = tmp_path / "target" / "debug" / name
    _touch(release, newer=False)
    _touch(debug, newer=True)
    monkeypatch.setenv(locate.ENV_DEV_TARGETS, str(tmp_path))
    monkeypatch.delenv(locate.ENV_BIN, raising=False)

    chosen = locate.locate_pet_harness()

    assert chosen == debug, f"选了 {chosen}：旧 release 抢走了新 debug 的位置"
    assert chosen.stat().st_mtime > release.stat().st_mtime


def test_a_fresh_release_still_wins_when_it_is_newer(tmp_path, monkeypatch):
    monkeypatch.setattr(locate, "REPO_ROOT", tmp_path / "elsewhere")
    name = locate.binary_name()
    release = tmp_path / "target" / "release" / name
    debug = tmp_path / "target" / "debug" / name
    _touch(release, newer=True)
    _touch(debug, newer=False)
    monkeypatch.setenv(locate.ENV_DEV_TARGETS, str(tmp_path))
    monkeypatch.delenv(locate.ENV_BIN, raising=False)

    assert locate.locate_pet_harness() == release


def test_the_override_still_beats_every_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(locate, "REPO_ROOT", tmp_path / "elsewhere")
    name = locate.binary_name()
    release = tmp_path / "target" / "release" / name
    _touch(release, newer=True)
    pinned = tmp_path / "pinned" / name
    _touch(pinned, newer=False)
    monkeypatch.setenv(locate.ENV_DEV_TARGETS, str(tmp_path))
    monkeypatch.setenv(locate.ENV_BIN, str(pinned))

    assert locate.locate_pet_harness() == pinned


def test_the_packaging_slot_wins_over_a_newer_ad_hoc_debug_build(tmp_path, monkeypatch):
    """打包槽里的 release 压过旁边**更新**的随手 debug：这是随包发的那一份。"""
    repo = _pin_fake_repo(tmp_path, monkeypatch)
    name = locate.binary_name()
    packaged = repo / "target" / "package" / "release" / name
    debug = repo / "target" / "debug" / name
    _touch(packaged, newer=False)
    _touch(debug, newer=True)

    chosen = locate.locate_pet_harness()

    assert chosen == packaged, f"选了 {chosen}：打包槽被更新的开发件抢走了"


def test_both_packaging_slot_profiles_are_candidates(tmp_path, monkeypatch):
    """`package/release` 与 `package/debug` 都得进候选清单（别只挑一个 profile）。"""
    repo = _pin_fake_repo(tmp_path, monkeypatch)
    name = locate.binary_name()
    candidates = list(locate.dev_candidates())

    assert repo / "target" / "package" / "release" / name in candidates
    assert repo / "target" / "package" / "debug" / name in candidates


def test_inside_the_packaging_slot_the_newer_profile_wins(tmp_path, monkeypatch):
    """同一槽里两个 profile 都有时，仍按 mtime 取最新（别退回“固定先看 release”）。"""
    repo = _pin_fake_repo(tmp_path, monkeypatch)
    name = locate.binary_name()
    packaged_release = repo / "target" / "package" / "release" / name
    packaged_debug = repo / "target" / "package" / "debug" / name
    plain_debug = repo / "target" / "debug" / name
    _touch(packaged_release, newer=False)
    _touch(packaged_debug, newer=True)
    _touch(plain_debug, newer=True)          # 更外层、还更新一点：槽优先级说了算（不是 mtime）
    _bump(plain_debug, seconds=60)

    assert locate.locate_pet_harness() == packaged_debug


def test_without_a_packaging_slot_the_older_rule_still_holds(tmp_path, monkeypatch):
    """没有打包槽时行为不变：普通 `target/` 里仍然取最新那份 release/debug。"""
    repo = _pin_fake_repo(tmp_path, monkeypatch)
    name = locate.binary_name()
    release = repo / "target" / "release" / name
    debug = repo / "target" / "debug" / name
    _touch(release, newer=False)
    _touch(debug, newer=True)

    assert locate.locate_pet_harness() == debug


def test_the_packaging_slot_shows_up_in_the_failure_list(tmp_path, monkeypatch):
    """找不到时报错清单也要点名打包槽，人才知道该去哪儿 `cargo build`。"""
    repo = _pin_fake_repo(tmp_path, monkeypatch)
    name = locate.binary_name()

    with pytest.raises(locate.HarnessBinaryMissing) as error:
        locate.locate_pet_harness()

    listed = "\n".join(str(item) for item in error.value.searched)
    assert str(repo / "target" / "package" / "release" / name) in listed


def test_no_candidate_at_all_reports_where_it_looked(monkeypatch):
    monkeypatch.setenv(locate.ENV_DEV_TARGETS, str(_a_missing_dir()))
    monkeypatch.delenv(locate.ENV_BIN, raising=False)
    # 真机上可能还有别的开发树存在，这里只验证"找不到时把搜过的地方列出来"这条契约。
    try:
        found = locate.locate_pet_harness()
    except locate.HarnessBinaryMissing as error:
        assert error.searched, "找不到时没有列出搜索清单"
        assert any("target" in str(item) for item in error.searched)
    else:                                    # pragma: no cover - 本机确实有开发树时走这里
        assert found.exists()
        pytest.skip(f"本机开发树里有现成的 pet-harness：{found}")


def _a_missing_dir():
    import tempfile
    from pathlib import Path

    return Path(tempfile.gettempdir()) / "pet-harness-locate-not-here"
