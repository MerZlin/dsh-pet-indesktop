# -*- coding: utf-8 -*-
"""DSH 桥接插件的离线安装链（用户侧零 npm/pnpm/registry）。

目标不是「美化 Node 报错」，而是让普通用户装联动时**根本不需要 Node**：
桥插件随桌宠预打包（零运行时依赖），安装 = 本地复制 + 校验，卸载 = 删目录 +
改清单。本文件就是这条链的机器验收，覆盖：

1. 无 node / 无 pnpm / 无缓存 / 离线：安装路径里没有任何子进程与网络；
2. 空格与中文路径；
3. 幂等重试（第二次不动盘）；
4. 半安装（目标残缺、残留 stage/trash）自愈；
5. 损坏（摘要不符 / 缺文件 / 声明了运行时依赖）拒绝安装且不留半成品；
6. 只读失败给人话，不给人 traceback；
7. DSH 已在运行时把「要重启」说清楚；
8. 启动自检按**内容**判陈旧（升级后刷新副本），而不只看 link 路径；
9. 卸载不依赖 any Node 工具；
10. 真实 Node 只用于隔离验证「装进去的副本能被 import」，且不出网；
11. 安装/自检刷新/卸载是**按 profile 的跨进程事务**（共用
    ``pet.config_write_lock``）：锁覆盖 sweep/复制/清单读改写/删除整段，重叠的
    sweep 不会互删在途 stage/trash，用户关掉联动后迟到的自检不得把它重新登记；
12. 脏清单（合法 JSON 数组、``dsh``/``dsh.profile`` 非对象、``dependencies``
    非对象）一律**拒绝修改**并可见失败，绝不覆盖用户文件。

隔离纪律：所有安装目标都在 tmp_path 下，真实 HOME/APPDATA/DSH profile 一律不碰。
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from pet import agent_link
from pet import config_write_lock as cwl
from pet.agent_link import DshMonitor, bridge_install

REPO_ROOT = Path(__file__).resolve().parent.parent


# --------------------------------------------------------------------- 造件
def make_bundle(
    root: Path,
    *,
    index_body: str = "export const apply = () => {};\n",
    version: str = "0.2.0",
    manifest_extra: dict | None = None,
) -> Path:
    """一个形状合法的桥插件目录（零运行时依赖）。"""
    bridge = root / "dsh-pet-bridge"
    bridge.mkdir(parents=True, exist_ok=True)
    manifest = {
        "name": "@dsh-pet/bridge",
        "version": version,
        "private": True,
        "type": "module",
        "main": "index.js",
        "exports": {".": "./index.js"},
        "files": ["index.js", "cordis.patch.yml"],
        "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
    }
    if manifest_extra:
        manifest.update(manifest_extra)
    (bridge / "package.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (bridge / "index.js").write_text(index_body, encoding="utf-8")
    (bridge / "cordis.patch.yml").write_text(
        "- insert:\n    - id: dsh-pet-bridge\n      name: '@dsh-pet/bridge'\n",
        encoding="utf-8",
    )
    return bridge


def make_profile(home: Path, name: str = "web", *, deps: dict | None = None,
                 bundles: list[str] | None = None) -> Path:
    profile = home / "profiles" / name
    profile.mkdir(parents=True, exist_ok=True)
    data = {"name": f"dsh-profile-{name}", "private": True, "dependencies": dict(deps or {})}
    if bundles is not None:
        data["dsh"] = {"profile": {"bundles": list(bundles)}}
    (profile / "package.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return profile


def installed_dir(profile: Path) -> Path:
    return profile / "node_modules" / "@dsh-pet" / "bridge"


def manifest_of(profile: Path) -> dict:
    return json.loads((profile / "package.json").read_text(encoding="utf-8"))


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """(home, bundle)：profile 家目录与内置插件目录都落在 tmp_path 里。"""
    home = tmp_path / "dsh-home"
    home.mkdir()
    bundle = make_bundle(tmp_path / "app" / "_internal" / "integrations")
    monkeypatch.setattr(agent_link, "DSH_PROFILE_HOME", home)
    monkeypatch.setattr(
        DshMonitor, "bundled_plugin_dir", classmethod(lambda cls: bundle)
    )
    # 「DSH 现在有没有在跑」的探针在离线用例里不该真去连端口
    monkeypatch.setattr(agent_link, "_dsh_runtime_hint", lambda: "")
    return home, bundle


# ------------------------------------------------------- 1. 无 node/pnpm/网络
class TestNoNodeNoPnpmNoNetwork:
    def test_install_succeeds_without_any_node_tool(self, isolated, monkeypatch):
        """PATH 是空的、node/pnpm 全找不到、任何子进程都判红——安装照样成功。"""
        home, bundle = isolated
        profile = make_profile(home)
        monkeypatch.setenv("PATH", "")
        monkeypatch.setattr(shutil, "which", lambda *a, **k: None)

        def _no_subprocess(*a, **k):  # pragma: no cover - 触发即失败
            raise AssertionError(f"离线安装不得起子进程: {a[:1]}")

        monkeypatch.setattr(subprocess, "run", _no_subprocess)
        monkeypatch.setattr(subprocess, "Popen", _no_subprocess)
        monkeypatch.setattr(subprocess, "call", _no_subprocess)
        monkeypatch.setattr(subprocess, "check_output", _no_subprocess)

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert (installed_dir(profile) / "index.js").is_file()
        assert profile.name in message

    def test_install_touches_no_network(self, isolated, monkeypatch):
        """离线：安装路径不建任何 socket（隔离探针后连 127.0.0.1 都不许）。"""
        home, _bundle = isolated
        profile = make_profile(home)

        def _no_socket(*a, **k):  # pragma: no cover - 触发即失败
            raise AssertionError("离线安装不得建 socket")

        monkeypatch.setattr(socket, "socket", _no_socket)
        monkeypatch.setattr(socket, "create_connection", _no_socket)

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert (installed_dir(profile) / "package.json").is_file()

    def test_manifest_records_provenance_and_bundle_layer(self, isolated):
        """安装后清单里必须有依赖条目（来源）与 bundles 层（dsh 加载入口）。"""
        home, bundle = isolated
        profile = make_profile(home)

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        data = manifest_of(profile)
        assert data["dependencies"][agent_link.DSH_PLUGIN_NAME] == f"link:{bundle}"
        assert agent_link.DSH_PLUGIN_NAME in data["dsh"]["profile"]["bundles"]

    def test_fresh_dsh_without_any_profile_still_gets_one(self, isolated):
        """从未运行过的 dsh 没有 profile：按 initProfile 三件套补出来再装。"""
        home, _bundle = isolated
        ok, message = DshMonitor.install_bridge()
        assert ok is True, message
        profile = home / "profiles" / "web"
        assert (profile / "node_modules" / "@dsh-pet" / "bridge" / "index.js").is_file()
        assert (profile / "pnpm-workspace.yaml").is_file()

    def test_no_third_party_package_is_ever_invoked(self, isolated, monkeypatch):
        """生产依赖必须为零：插件清单声明任何运行时依赖都应拒装（离线装不上）。"""
        home, bundle = isolated
        make_profile(home)
        manifest = json.loads((bundle / "package.json").read_text(encoding="utf-8"))
        manifest["dependencies"] = {"@deepseek-ai/dsh-llm": "^1.0.0"}
        (bundle / "package.json").write_text(json.dumps(manifest), encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "@deepseek-ai/dsh-llm" in message, message


# ------------------------------------------------------------- 2. 路径形态
class TestAwkwardPaths:
    def test_space_and_chinese_paths(self, tmp_path, monkeypatch):
        """带空格 + 中文 + 中文用户名的 profile 路径照样装得上。"""
        home = tmp_path / "C 盘 磁盘" / "用户 数据" / ".dsh"
        home.mkdir(parents=True)
        bundle = make_bundle(tmp_path / "Program Files 安装目录" / "桌宠 内核" / "integrations")
        monkeypatch.setattr(agent_link, "DSH_PROFILE_HOME", home)
        monkeypatch.setattr(DshMonitor, "bundled_plugin_dir", classmethod(lambda cls: bundle))
        monkeypatch.setattr(agent_link, "_dsh_runtime_hint", lambda: "")
        profile = make_profile(home, name="网页 预设")

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert (installed_dir(profile) / "cordis.patch.yml").is_file()
        assert "网页 预设" in message


# ------------------------------------------------------------- 3. 幂等重试
class TestIdempotency:
    def test_second_install_changes_nothing(self, isolated):
        home, _bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        idx = installed_dir(profile) / "index.js"
        before = (idx.stat().st_mtime_ns, idx.read_bytes(), manifest_of(profile))
        backups_before = sorted(profile.glob("package.json.bak-*"))

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        after = (idx.stat().st_mtime_ns, idx.read_bytes(), manifest_of(profile))
        assert after == before, "第二次安装不得改文件内容/清单"
        assert sorted(profile.glob("package.json.bak-*")) == backups_before, \
            "没有实际改动时不该再产一份 package.json 备份"
        assert not list((profile / "node_modules" / "@dsh-pet").glob(".dsh-pet-bridge-*")), \
            "安装收尾不得留下临时目录"


# ------------------------------------------------------------- 4. 半安装自愈
class TestHalfInstallRecovery:
    def test_incomplete_target_is_replaced(self, isolated):
        """目标只有半个包（缺 package.json）→ 视为损坏并整体替换。"""
        home, _bundle = isolated
        profile = make_profile(home, deps={agent_link.DSH_PLUGIN_NAME: "link:W:/gone"})
        target = installed_dir(profile)
        target.mkdir(parents=True)
        (target / "index.js").write_text("broken", encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert json.loads((target / "package.json").read_text(encoding="utf-8"))["version"]

    def test_leftover_stage_directory_is_swept(self, isolated):
        home, _bundle = isolated
        profile = make_profile(home)
        scope = profile / "node_modules" / "@dsh-pet"
        scope.mkdir(parents=True)
        stale_stage = scope / f"{bridge_install.STAGE_PREFIX}dead"
        stale_stage.mkdir()
        (stale_stage / "junk").write_text("x", encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert not stale_stage.exists(), "崩溃遗留的暂存目录必须清掉"

    def test_leftover_trash_without_target_is_recovered(self, isolated):
        """上一轮在「目标已挪走、新副本还没就位」时崩了：残留 old-* 要被认领。"""
        home, _bundle = isolated
        profile = make_profile(home)
        scope = profile / "node_modules" / "@dsh-pet"
        scope.mkdir(parents=True)
        trash = scope / f"{bridge_install.TRASH_PREFIX}dead"
        trash.mkdir()
        (trash / "stale.txt").write_text("x", encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert not trash.exists(), "残留的旧目录必须收尾（不留垃圾）"
        assert (installed_dir(profile) / "index.js").is_file()


# ------------------------------------------- 4b. 旧 pnpm 安装留下的链接不会被踩坏
def _win_oserror(winerror: int, text: str) -> OSError:
    """合成一个带 ``winerror`` 的 OSError（本机合成不出的 Win32 错误码用）。

    Windows 专属错误（如 448 不受信任的装入点）只在特定卷/权限组合下出现，测试
    无法真实制造；这里把它当作「操作系统边界替身」注入，断言产品侧的分流与文案。
    """
    exc = OSError(0, text)
    exc.winerror = winerror
    return exc


def _make_junction(link: Path, target: Path) -> bool:
    """建一个真 junction（旧 pnpm 的本地目录依赖在 Windows 上就是这个形状）。

    只用于测试：产品代码里刻意不起子进程。建不出来（无权限/非 Windows）返回 False。
    """
    if os.name != "nt":
        return False
    link.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    return proc.returncode == 0 and link.exists()


class TestLegacyJunction:
    def test_replacing_a_junction_never_eats_its_target(self, isolated, tmp_path):
        """旧 pnpm 装的是指向**别的构建目录**的 junction：换成本地副本时不许踩进链接。

        两个坑都在这一条里：``shutil.rmtree`` 在 Windows 上会跟进 junction（真按目录
        删就把链接目标清空），而「删不掉就 ignore_errors」会留下一个退役的旧副本。
        """
        home, bundle = isolated
        profile = make_profile(home)
        old_build = tmp_path / "old-build" / "dsh-pet-bridge"
        shutil.copytree(bundle, old_build)
        (old_build / "index.js").write_text("// v1\n", encoding="utf-8")
        target = installed_dir(profile)
        if not _make_junction(target, old_build):
            pytest.skip("无法创建 junction（非 Windows 或无权限）")
        before = sorted(p.name for p in old_build.iterdir())
        # 链接一律算「要迁移成本地副本」（旧判据把它分成 stale/current 两种：指向别的
        # 构建目录 = stale，指向当前随包目录 = current——后者让旧链接永不迁移）。
        assert bridge_install.inspect_install(profile, bundle) == "linked"

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert sorted(p.name for p in old_build.iterdir()) == before, \
            "链接目标被误删了（rmtree 跟进 junction）"
        assert not target.is_symlink() and target.is_dir()
        assert (target / "index.js").read_text(encoding="utf-8") != "// v1\n"
        # 退役的 junction 必须被摘掉而不是「删不掉就算了」：rmtree 在 junction 上
        # 要么跟进（吃掉目标）要么直接拒绝（ignore_errors 吞掉、留下垃圾）。
        assert not list(target.parent.glob(bridge_install.TRASH_PREFIX + "*")), \
            "替换后不得留下退役的旧副本（含链接形态）"

    def test_uninstalling_a_junction_only_removes_the_link(self, isolated):
        home, bundle = isolated
        profile = make_profile(home, deps={agent_link.DSH_PLUGIN_NAME: f"link:{bundle}"},
                               bundles=[agent_link.DSH_PLUGIN_NAME])
        target = installed_dir(profile)
        if not _make_junction(target, bundle):
            pytest.skip("无法创建 junction（非 Windows 或无权限）")
        before = sorted(p.name for p in bundle.iterdir())

        assert DshMonitor.uninstall_bridge() is True

        assert not target.exists()
        assert sorted(p.name for p in bundle.iterdir()) == before, \
            "卸载踩进了链接目标（源插件目录被删）"

    def test_live_junction_onto_the_current_bundle_is_migrated(self, isolated):
        """链接指向**当前**随包目录：也必须迁移成本地副本，不许判成「已是最新」。

        旧 pnpm 安装的 junction 就是指向程序目录的：``resolve()`` 相等只证明「现在
        读得到同一份文件」，不证明「装的是副本」。判成 current 的后果是这条链接
        永不迁移——程序目录一改名/卸载，profile 里的 bundles 就指向解析不到的包
        （2026-09 事故同型），而自检每次都报「一切正常」。
        """
        home, bundle = isolated
        profile = make_profile(home)
        target = installed_dir(profile)
        if not _make_junction(target, bundle):
            pytest.skip("无法创建 junction（非 Windows 或无权限）")

        assert bridge_install.inspect_install(profile, bundle) == "linked"

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert not bridge_install._is_link(target), "旧链接没有被替换成本地副本"
        assert (target / "index.js").is_file()
        assert (bundle / "index.js").is_file(), "迁移踩进了链接目标"

    def test_untrusted_mount_point_link_still_migrates(self, isolated, monkeypatch):
        """旧链接被系统判成「不受信任的装入点」（WinError 448）时也要能迁移。

        真机事故（2026-11-02）：``C:\\Users\\<u>\\.dsh\\profiles\\*\\node_modules\\@dsh-pet\\bridge``
        被 Windows 拒绝对它做任何途经它的创建/移动操作，``os.replace(链接, trash)``
        直接报 448 ⇒ 三个 profile 的自检全部失败、那一格永远停在旧链接上，DSH 也
        起不来。所以旧链接**只摘重解析点**（``RemoveDirectoryW`` 不途经它），不靠
        改名搬走。448 无法在本机合成，故按「操作系统边界替身」注入。
        """
        home, bundle = isolated
        profile = make_profile(home)
        target = installed_dir(profile)
        if not _make_junction(target, bundle):
            pytest.skip("无法创建 junction（非 Windows 或无权限）")
        real_replace = os.replace

        def refuse_reparse_move(src, dst, *args, **kwargs):
            if bridge_install._is_link(Path(src)):
                raise _win_oserror(448, "无法遍历该路径，因为它包含不受信任的装入点")
            return real_replace(src, dst, *args, **kwargs)

        monkeypatch.setattr(bridge_install.os, "replace", refuse_reparse_move)

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert not bridge_install._is_link(target)
        assert (target / "index.js").is_file()
        assert (bundle / "index.js").is_file(), "迁移踩进了链接目标"
        assert not list(target.parent.glob(bridge_install.TRASH_PREFIX + "*")), \
            "退役的旧链接必须被摘掉（不许留垃圾）"

    def test_untrusted_mount_point_error_is_translated_for_users(self):
        """448 必须翻成人话：用户看得懂「旧版链接被系统判为不受信任的装入点」。"""
        exc = _win_oserror(448, "无法遍历该路径，因为它包含不受信任的装入点")

        message = bridge_install.human_os_error("安装桥接插件", exc, Path("C:/x/@dsh-pet/bridge"))

        assert "装入点" in message or "链接" in message
        assert "无法遍历该路径" not in message, "不得把 Win32 原文直接丢给用户"
        assert "OSError" not in message and "Traceback" not in message


# --------------------------------------------------------------- 5. 损坏
class TestCorruptBundle:
    def test_digest_mismatch_refuses_and_leaves_profile_untouched(self, isolated):
        home, bundle = isolated
        profile = make_profile(home)
        digests = bridge_install.file_digests(bundle)
        (bundle / bridge_install.DIGEST_FILE).write_text(
            json.dumps({k: v for k, v in digests.items()}, ensure_ascii=False), encoding="utf-8"
        )
        (bundle / "index.js").write_text("// tampered\n", encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "index.js" in message, message
        assert not installed_dir(profile).exists(), "校验不过时不得留下装了一半的副本"

    def test_missing_required_file_is_named(self, isolated):
        home, bundle = isolated
        profile = make_profile(home)
        (bundle / "cordis.patch.yml").unlink()

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "cordis.patch.yml" in message, message
        assert not installed_dir(profile).exists()

    def test_patch_target_escaping_the_bundle_is_refused(self, isolated):
        home, bundle = isolated
        make_profile(home)
        manifest = json.loads((bundle / "package.json").read_text(encoding="utf-8"))
        manifest["dsh"] = {"bundle": {"patch": "../outside.yml"}}
        (bundle / "package.json").write_text(json.dumps(manifest), encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "cordis.patch.yml" in message or "越出" in message, message

    def test_corrupt_package_json_is_reported_as_damage(self, isolated):
        home, bundle = isolated
        make_profile(home)
        (bundle / "package.json").write_text("{ not json", encoding="utf-8")

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "package.json" in message, message


# ------------------------------------------------------------ 6. 只读失败人话
class TestReadOnlyFailure:
    def test_permission_error_is_reported_in_plain_language(
            self, isolated, monkeypatch, caplog):
        home, _bundle = isolated
        profile = make_profile(home)

        def _denied(*a, **k):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(bridge_install, "_copy_files", _denied)

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "权限" in message, message
        assert "Traceback" not in message and "PermissionError" not in message, message
        assert not installed_dir(profile).exists(), "失败后不得留半成品"
        scope = profile / "node_modules" / "@dsh-pet"
        assert not scope.exists() or not list(scope.glob(bridge_install.STAGE_PREFIX + "*")), \
            "失败后不得留暂存目录"

    def test_read_only_target_never_deletes_the_working_copy(self, isolated, monkeypatch):
        """替换失败要回滚到原副本：宁可留着旧的，也不能让用户既没新的也没旧的。"""
        home, bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        target = installed_dir(profile)
        before = (target / "index.js").read_bytes()

        real_replace = os.replace

        def _failing_replace(src, dst, *a, **k):
            if Path(src).name.startswith(bridge_install.STAGE_PREFIX):
                raise PermissionError(13, "Permission denied")
            return real_replace(src, dst, *a, **k)

        monkeypatch.setattr(bridge_install.os, "replace", _failing_replace)
        # 源换了内容（模拟升级），装好的副本因此过期 → 走替换分支 → 替换失败
        (bundle / "index.js").write_text("export const apply = () => {}; // v2\n",
                                        encoding="utf-8")

        result = bridge_install.install(profile, bundle)

        assert result.status == "failed", result
        assert (target / "index.js").read_bytes() == before, \
            "替换失败必须把原副本放回原位（不能既没新的也没旧的）"


# --------------------------------------------------------- 7. 重启提示
class TestRestartHint:
    def test_running_dsh_makes_the_restart_requirement_explicit(self, isolated, monkeypatch):
        home, _bundle = isolated
        make_profile(home)
        monkeypatch.setattr(agent_link, "_dsh_runtime_hint", lambda: "检测到 DSH 正在运行")

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert "检测到 DSH 正在运行" in message
        assert "重启" in message

    def test_probe_sees_a_running_web_service(self, monkeypatch):
        """真探针：候选端口上有服务在听 → 判定「正在运行」。"""
        from pet import harness_launcher

        monkeypatch.setattr(
            harness_launcher, "is_running", lambda port=0: int(port) == 3080
        )
        monkeypatch.setattr(harness_launcher, "desktop_process_running", lambda: False)

        hint = agent_link._dsh_runtime_hint()

        assert "正在运行" in hint
        assert "3080" in hint, hint

    def test_probe_is_silent_when_nothing_runs(self, monkeypatch):
        from pet import harness_launcher

        monkeypatch.setattr(harness_launcher, "is_running", lambda port=0: False)
        monkeypatch.setattr(harness_launcher, "desktop_process_running", lambda: False)
        assert agent_link._dsh_runtime_hint() == ""

    def test_probe_budget_covers_only_the_two_web_ports(self, monkeypatch):
        """探测有预算：只探两个 web 端口（3080 在先），桌面端走进程判定。

        ``harness_launcher.is_running`` 每次最多等 0.5 s；本机实测「端口不通又不
        立刻拒绝」时三个候选会吃掉 1.5 s。预算把上限钉在两跳，且第一跳必须是
        官方默认端口（最常见的情形一次命中）。
        """
        from pet import harness_launcher

        probed: list[int] = []
        monkeypatch.setattr(
            harness_launcher, "is_running", lambda port=0: probed.append(port) or False
        )
        desktop: list[int] = []
        monkeypatch.setattr(
            harness_launcher, "desktop_process_running", lambda: desktop.append(1) or False
        )

        assert agent_link._dsh_runtime_hint() == ""

        assert probed[0] == 3080, probed
        assert len(probed) <= 2, probed
        assert desktop == [1], "端口都不通时必须再问一次桌面端进程"


# ------------------------------------------------- 8. 启动自检：按内容判陈旧
class TestSelfCheckByContent:
    def test_upgrade_with_same_path_is_detected_and_refreshed(self, isolated):
        """装好之后换了一个版本的桥（同路径新内容）→ 自检要判陈旧并刷成新内容。

        pnpm link: 时代这里天然生效（链接跟着程序目录走），改成离线副本后
        必须由内容摘要来判，否则升级后 dsh 一直加载旧副本。
        """
        home, bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        old = (installed_dir(profile) / "index.js").read_text(encoding="utf-8")
        (bundle / "index.js").write_text("export const apply = () => {}; // v2\n",
                                        encoding="utf-8")

        stale = DshMonitor.bridge_install_stale()
        refreshed = DshMonitor.refresh_stale_bridge_installs()

        assert [name for name, _reason in stale] == ["web"], stale
        assert refreshed == ["web"]
        assert (installed_dir(profile) / "index.js").read_text(encoding="utf-8") != old

    def test_v1_copy_upgrades_to_v2_and_gains_channel_js(self, isolated):
        """v1 副本（只有 index.js/patch）→ v2 源（多出 channel.js）必须自动刷新。

        这就是 0.2.0 → 2.0.0 的真实升级路径：dsh 一直按同一条 path 加载，副本里
        少了 channel.js 就等于"通道没装"，而自检只看路径的话永远发现不了。
        """
        home, bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        assert not (installed_dir(profile) / "channel.js").exists()

        # 源换成 v2 形状：清单 files 多一个文件，磁盘上多一个文件。
        manifest = json.loads((bundle / "package.json").read_text(encoding="utf-8"))
        manifest["version"] = "2.0.0"
        manifest["files"] = ["index.js", "channel.js", "cordis.patch.yml"]
        (bundle / "package.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        (bundle / "channel.js").write_text(
            "export const applyChannel = () => {};\n", encoding="utf-8")

        stale = DshMonitor.bridge_install_stale()
        assert [name for name, _reason in stale] == ["web"], stale
        assert DshMonitor.refresh_stale_bridge_installs() == ["web"]
        assert (installed_dir(profile) / "channel.js").is_file(), (
            "刷新必须把新增的 channel.js 一起带过去")
        assert json.loads((installed_dir(profile) / "package.json").read_text(
            encoding="utf-8"))["version"] == "2.0.0"
        assert DshMonitor.bridge_install_stale() == []

    def test_current_install_is_not_stale(self, isolated):
        home, _bundle = isolated
        make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        assert DshMonitor.bridge_install_stale() == []

    def test_profile_without_plugin_is_never_touched_by_the_self_check(self, isolated):
        """启动自检只修不装：没装插件的 profile 一个字节都不许动。"""
        home, _bundle = isolated
        profile = make_profile(home, deps={"dsh-other": "^1.0.0"})
        before = (profile / "package.json").read_bytes()

        assert DshMonitor.bridge_install_stale() == []
        assert DshMonitor.refresh_stale_bridge_installs() == []
        assert (profile / "package.json").read_bytes() == before
        assert not (profile / "node_modules").exists()


# ---------------------------------------------------------- 9. 卸载（零 Node）
class TestUninstall:
    def test_uninstall_removes_copy_and_manifest_entries(self, isolated):
        home, _bundle = isolated
        profile = make_profile(home, deps={"keep-me": "^1.0.0"})
        assert DshMonitor.install_bridge()[0] is True

        assert DshMonitor.uninstall_bridge() is True

        data = manifest_of(profile)
        assert agent_link.DSH_PLUGIN_NAME not in data["dependencies"]
        assert data["dependencies"]["keep-me"] == "^1.0.0"
        assert agent_link.DSH_PLUGIN_NAME not in (
            (data.get("dsh") or {}).get("profile") or {}
        ).get("bundles", [])
        assert not installed_dir(profile).exists()
        assert list(profile.glob("package.json.bak-*")), "手改清单前必须留备份"

    def test_uninstall_is_idempotent(self, isolated):
        home, _bundle = isolated
        make_profile(home)
        assert DshMonitor.uninstall_bridge() is True
        assert DshMonitor.uninstall_bridge() is True


# ----------------------------------------------------- 10. 真实 Node（隔离、不出网）
class TestRealNodeImport:
    def test_installed_copy_imports_with_real_node(self, isolated, tmp_path, monkeypatch):
        """真 Node 只用来证明「装进 profile 的那份副本能被 import」，不出网。"""
        node = shutil.which("node")
        if not node:
            pytest.skip("本机没有 node，跳过真机 import 验证")
        home, _stub_bundle = isolated
        profile = make_profile(home)
        # 用真插件源码（零依赖）当源，验证的是真实 index.js 而不是桩
        real = REPO_ROOT / "integrations" / "dsh-pet-bridge"
        if not (real / "index.js").is_file():
            pytest.skip("仓库内没有桥插件源码")
        bundle = tmp_path / "real" / "dsh-pet-bridge"
        bundle.mkdir(parents=True)
        # 按真实清单的 files 复制（v2 起含 channel.js）：漏一个文件就会被
        # verify_bundle 判「缺文件」，这正是它该做的事。
        manifest = json.loads((real / "package.json").read_text(encoding="utf-8"))
        for name in ["package.json", *manifest.get("files", [])]:
            shutil.copyfile(real / name, bundle / name)
        monkeypatch.setattr(
            DshMonitor, "bundled_plugin_dir", classmethod(lambda cls: bundle)
        )

        assert DshMonitor.install_bridge()[0] is True
        target = installed_dir(profile) / "index.js"
        script = (
            "const u = require('node:url').pathToFileURL(process.argv[1]).href;"
            "import(u).then(m => { if (typeof m.apply !== 'function')"
            " { console.error('no apply'); process.exit(3); } process.exit(0); })"
            ".catch(e => { console.error(String(e && e.code || e)); process.exit(4); });"
        )
        proc = subprocess.run(
            [node, "-e", script, str(target)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=60, cwd=str(profile),
        )
        assert proc.returncode == 0, f"{proc.stdout}\n{proc.stderr}"
        assert "ERR_MODULE_NOT_FOUND" not in (proc.stderr or "")


# ------------------------------- 11. 按 profile 的跨进程事务锁（安装/自检/卸载）
#: 真子进程：**先占住 profile 锁**，再在锁内留下自己在途的 stage（或把正式副本挪成
#: trash，模拟「旧副本已挪走、新副本还没就位」），然后等哨兵。
#:
#: 「重叠的 sweep 不得互删在途 stage/trash」只能这么证明：父进程必须拿不到锁。
#: 单进程里的两个线程证明不了跨进程语义（``pet/config_write_lock.py`` 的口径）。
_LOCK_CHILD = r"""
import os, sys, time
sys.path.insert(0, os.environ["BRIDGE_REPO"])
from pathlib import Path
from pet import config_write_lock as cwl

profile = Path(os.environ["BRIDGE_PROFILE"])
marker = Path(os.environ["BRIDGE_MARKER"])
mode = os.environ["BRIDGE_MODE"]
release = Path(os.environ["BRIDGE_RELEASE"])
target = profile / "node_modules" / "@dsh-pet" / "bridge"

with cwl.config_write_lock(profile, timeout=10.0):
    if mode == "swap":
        marker.parent.mkdir(parents=True, exist_ok=True)
        os.replace(target, marker)
    else:
        marker.mkdir(parents=True, exist_ok=True)
        (marker / "index.js").write_text("half-copied", encoding="utf-8")
    print("STAGED", flush=True)
    deadline = time.monotonic() + 60.0
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
print("RELEASED", flush=True)
"""


class _LockChild:
    """持有 profile 锁的真子进程（stdout 读线程 + **有界**等待，绝不无限挂）。"""

    def __init__(self, proc: subprocess.Popen) -> None:
        self.proc = proc
        self._lines: queue.Queue = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        try:
            for line in self.proc.stdout:
                self._lines.put(line)
        except Exception:  # noqa: BLE001 - 读线程只负责转送
            pass
        finally:
            self._lines.put(None)

    def wait_token(self, token: str, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        seen: list[str] = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.kill()
                raise AssertionError(f"子进程未在 {timeout}s 内输出 {token}（已见 {seen}）")
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                raise AssertionError(
                    f"子进程输出结束仍未出现 {token}（已见 {seen}，退出码 "
                    f"{self.proc.poll()}）")
            text = line.strip()
            if text == token:
                return
            seen.append(text)

    def join(self, timeout: float = 60.0) -> None:
        try:
            code = self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()
            raise AssertionError(f"子进程未在 {timeout}s 内退出")
        assert code == 0, f"子进程退出码 {code}"

    def kill(self) -> None:
        try:
            self.proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=10)
        except Exception:  # noqa: BLE001
            pass


def _hold_profile_lock(profile: Path, marker: Path, mode: str):
    """起子进程占住 profile 锁并等它确认「锁内在途状态已就位」。"""
    env = dict(os.environ)
    env.update({
        "BRIDGE_REPO": str(REPO_ROOT),
        "BRIDGE_PROFILE": str(profile),
        "BRIDGE_MARKER": str(marker),
        "BRIDGE_MODE": mode,
        "BRIDGE_RELEASE": str(marker.parent / "release.sentinel"),
    })
    child = _LockChild(subprocess.Popen(
        [sys.executable, "-c", _LOCK_CHILD], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        cwd=str(REPO_ROOT),
    ))
    child.wait_token("STAGED")
    return child, Path(env["BRIDGE_RELEASE"])


def _release(child: _LockChild, release: Path) -> None:
    release.parent.mkdir(parents=True, exist_ok=True)
    release.write_text("go", encoding="utf-8")
    child.join()


def _locked_by_another_thread(profile: Path, *, timeout: float = 0.05) -> bool:
    """从**另一个线程**试着拿 profile 锁：True = 锁此刻确实被占着。

    这是「事务覆盖率」的证据：把探针插进 sweep/复制/清单写/删除的调用点，就能
    证明那一步确实在锁内（而不是只在函数入口拿了一下锁）。
    """
    box: dict[str, bool] = {}

    def probe() -> None:
        try:
            with cwl.config_write_lock(profile, timeout=timeout):
                box["held"] = False
        except cwl.WriteLockTimeout:
            box["held"] = True

    thread = threading.Thread(target=probe, daemon=True)
    thread.start()
    thread.join(20)
    assert not thread.is_alive(), "锁探针线程没有收敛"
    return box.get("held", False)


class TestProfileTransactionLock:
    def test_install_holds_the_lock_across_copy_and_manifest(self, isolated, monkeypatch):
        """复制副本与清单读改写都在**同一段**持锁里（不是各锁各的）。

        ``gap`` 是关键证据：它在 ``bridge_install.install()`` 返回之后、写清单之前
        采样——若两步各自加锁，这一步就会看到锁是自由的（别的写者能挤进来）。
        """
        home, _bundle = isolated
        profile = make_profile(home)
        seen: dict[str, bool] = {}

        real_copy = bridge_install._copy_files

        def copy_spy(bundle_dir, stage, files):
            seen["copy"] = _locked_by_another_thread(profile)
            return real_copy(bundle_dir, stage, files)

        real_sweep = bridge_install._sweep_locked

        def sweep_spy(profile_dir):
            seen["sweep"] = _locked_by_another_thread(profile_dir)
            return real_sweep(profile_dir)

        real_install = bridge_install.install

        def install_spy(profile_dir, bundle_dir, **kwargs):
            result = real_install(profile_dir, bundle_dir, **kwargs)
            # 副本已落盘、清单还没写的这一瞬间：整段事务锁必须仍然握着
            seen["gap"] = _locked_by_another_thread(profile)
            return result

        real_write = agent_link._write_manifest_atomic

        def write_spy(profile_dir, pkg):
            seen["manifest"] = _locked_by_another_thread(profile)
            return real_write(profile_dir, pkg)

        monkeypatch.setattr(bridge_install, "_copy_files", copy_spy)
        monkeypatch.setattr(bridge_install, "_sweep_locked", sweep_spy)
        monkeypatch.setattr(bridge_install, "install", install_spy)
        monkeypatch.setattr(agent_link, "_write_manifest_atomic", write_spy)

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert seen.get("sweep") is True, "清理崩溃残留时没有持有 profile 锁"
        assert seen.get("copy") is True, "复制副本时没有持有 profile 锁"
        assert seen.get("gap") is True, "副本与清单之间松了锁（别的写者能挤进来）"
        assert seen.get("manifest") is True, "清单读改写不在 profile 锁内"

    def test_uninstall_holds_the_lock_across_manifest_and_delete(self, isolated, monkeypatch):
        """卸载同样是**一段**事务：删登记与删副本都在锁内（先清单后副本）。"""
        home, _bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        seen: dict[str, bool] = {}

        real_write = agent_link._write_manifest_atomic

        def write_spy(profile_dir, pkg):
            seen["manifest"] = _locked_by_another_thread(profile)
            return real_write(profile_dir, pkg)

        real_record = agent_link._set_plugin_record

        def record_spy(profile_dir, present, bundle_dir=None):
            changed = real_record(profile_dir, present, bundle_dir)
            # 登记已经删掉、副本还没删的这一瞬间：事务锁必须仍然握着
            seen["gap"] = _locked_by_another_thread(profile)
            return changed

        real_remove = bridge_install.remove

        def remove_spy(profile_dir, **kwargs):
            seen["remove"] = _locked_by_another_thread(profile)
            seen["order"] = agent_link.DSH_PLUGIN_NAME not in (
                json.loads((profile / "package.json").read_text(encoding="utf-8"))
                .get("dependencies") or {}
            )
            return real_remove(profile_dir, **kwargs)

        monkeypatch.setattr(agent_link, "_write_manifest_atomic", write_spy)
        monkeypatch.setattr(agent_link, "_set_plugin_record", record_spy)
        monkeypatch.setattr(bridge_install, "remove", remove_spy)

        assert DshMonitor.uninstall_bridge() is True

        assert seen.get("manifest") is True, "删登记时没有持有 profile 锁"
        assert seen.get("gap") is True, "登记与副本之间松了锁（别的写者能挤进来）"
        assert seen.get("remove") is True, "删副本不在 profile 锁内"
        assert seen.get("order") is True, "卸载必须先删清单登记、再删副本"

    def test_another_process_keeps_its_in_flight_stage(self, isolated, monkeypatch):
        """另一个进程正在复制（锁内、stage 还在）：我们既不能删它，也不能硬装。

        旧实现（无锁）的 sweep 会把别人的在途暂存目录当成崩溃残留删掉，两个
        安装因此互踩——这正是「重叠 sweep 不得互删在途 stage」那条。
        """
        home, _bundle = isolated
        profile = make_profile(home)
        scope = profile / "node_modules" / "@dsh-pet"
        monkeypatch.setattr(bridge_install, "LOCK_TIMEOUT_S", 0.3, raising=False)
        stage = scope / f"{bridge_install.STAGE_PREFIX}inflight"
        child, release = _hold_profile_lock(profile, stage, "stage")
        try:
            assert stage.is_dir(), "子进程没在锁内留下在途暂存目录"
            ok, message = DshMonitor.install_bridge()

            assert ok is False, message
            assert "另一个进程" in message, message
            assert stage.is_dir(), "另一个进程在途的暂存目录被当成崩溃残留删掉了"
            assert not (scope / "bridge").exists(), "没拿到锁就动了正式副本"
        finally:
            _release(child, release)

        ok, message = DshMonitor.install_bridge()
        assert ok is True, message
        assert (installed_dir(profile) / "index.js").is_file()
        assert not stage.exists(), "锁释放之后，遗留的暂存目录才该被清掉"

    def test_competing_sweep_does_not_recover_a_trash_mid_swap(self, isolated, monkeypatch):
        """另一个进程正在「旧副本已挪走、新副本还没就位」的窗口里：不许抢先认领。

        旧实现的 sweep 看到「trash 在、target 不在」就把它认领回 target——在并发
        替换的窗口里这一步会把对方正要换掉的旧副本塞回去。
        """
        home, _bundle = isolated
        profile = make_profile(home)
        scope = profile / "node_modules" / "@dsh-pet"
        monkeypatch.setattr(bridge_install, "LOCK_TIMEOUT_S", 0.3, raising=False)
        assert DshMonitor.install_bridge()[0] is True
        trash = scope / f"{bridge_install.TRASH_PREFIX}inflight"
        child, release = _hold_profile_lock(profile, trash, "swap")
        try:
            assert trash.is_dir() and not (scope / "bridge").exists(), \
                "子进程没有停在替换窗口里"
            ok, message = DshMonitor.install_bridge()

            assert ok is False, message
            assert "另一个进程" in message, message
            assert trash.is_dir(), "在途的旧副本被别的进程提前收走了"
            assert not (scope / "bridge").exists(), "窗口没结束就抢先认领了旧副本"
        finally:
            _release(child, release)

        assert DshMonitor.install_bridge()[0] is True
        assert (installed_dir(profile) / "index.js").is_file()
        assert not list(scope.glob(bridge_install.TRASH_PREFIX + "*"))

    def test_two_processes_installing_concurrently_converge(self, isolated):
        """两个**真进程**同时装同一个 profile：都成功，收尾只剩一份完整副本。

        这条不依赖任何测试缝（子进程走产品的 ``install_bridge`` 本体）：跨进程
        互斥成立时它必然收敛；旧实现里这种重叠会以「没有写入权限」之类的
        ``os.replace`` 冲突收场。
        """
        home, bundle = isolated
        profile = make_profile(home)
        scope = profile / "node_modules" / "@dsh-pet"
        env = dict(os.environ)
        env.update({
            "BRIDGE_REPO": str(REPO_ROOT),
            "BRIDGE_HOME": str(home),
            "BRIDGE_BUNDLE": str(bundle),
        })
        script = (
            "import os, sys\n"
            "sys.path.insert(0, os.environ['BRIDGE_REPO'])\n"
            "from pathlib import Path\n"
            "from pet import agent_link\n"
            "from pet.agent_link import DshMonitor\n"
            "agent_link.DSH_PROFILE_HOME = Path(os.environ['BRIDGE_HOME'])\n"
            "DshMonitor.bundled_plugin_dir = classmethod("
            "lambda cls: Path(os.environ['BRIDGE_BUNDLE']))\n"
            "agent_link._dsh_runtime_hint = lambda: ''\n"
            "ok, msg = DshMonitor.install_bridge()\n"
            "print('OK' if ok else 'FAIL', flush=True)\n"
            "if not ok:\n"
            "    print(msg, flush=True)\n"
        )
        children = [
            _LockChild(subprocess.Popen(
                [sys.executable, "-c", script], env=env,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                cwd=str(REPO_ROOT),
            ))
            for _ in range(2)
        ]
        for child in children:
            child.wait_token("OK", timeout=120)
            child.join(120)

        assert bridge_install.verify_bundle(installed_dir(profile)).ok
        data = manifest_of(profile)
        assert data["dependencies"][agent_link.DSH_PLUGIN_NAME] == f"link:{bundle}"
        assert agent_link.DSH_PLUGIN_NAME in data["dsh"]["profile"]["bundles"]
        assert not list(scope.glob(bridge_install.STAGE_PREFIX + "*"))
        assert not list(scope.glob(bridge_install.TRASH_PREFIX + "*"))

    def test_unusable_lock_primitive_fails_closed_without_raising(self, isolated, monkeypatch):
        """锁本身坏掉（文件系统不支持字节区间锁等）也必须**收口**：

        安装/自检/卸载一律返回"失败"，不抛异常、不改盘——后台线程抛出未捕获异常
        就再也不会给出安装结论（UI 停在「正在安装…」）。这是操作系统边界，注入。
        """
        home, _bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        before = (profile / "package.json").read_bytes()

        def _broken(path):  # pragma: no cover - 触发路径固定抛
            raise cwl.ConfigWriteError("本平台不支持文件锁")

        monkeypatch.setattr(cwl, "_open_lock_fd", _broken)

        ok, message = DshMonitor.install_bridge()
        assert ok is False
        assert "锁" in message and "没有改动" in message, message
        assert DshMonitor.refresh_stale_bridge_installs() == []   # 不许抛
        assert DshMonitor.uninstall_bridge() is False             # 不许抛

        assert (profile / "package.json").read_bytes() == before
        assert (installed_dir(profile) / "index.js").is_file()

    def test_two_threads_installing_concurrently_converge(self, isolated):
        """同进程两个线程同时装：一个等另一个，收尾后只剩一份完整副本。"""
        home, bundle = isolated
        profile = make_profile(home)
        scope = profile / "node_modules" / "@dsh-pet"
        results: list = []

        def run() -> None:
            results.append(bridge_install.install(profile, bundle))

        threads = [threading.Thread(target=run, daemon=True) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not any(t.is_alive() for t in threads), "并发安装没有收敛"

        assert len(results) == 2
        assert all(r.ok for r in results), [r.reason for r in results]
        assert bridge_install.verify_bundle(installed_dir(profile)).ok
        assert not list(scope.glob(bridge_install.STAGE_PREFIX + "*"))
        assert not list(scope.glob(bridge_install.TRASH_PREFIX + "*"))


# ------------------------------- 12. 迟到的自检不得把用户刚关掉的插件装回来
class TestLateSelfCheckAfterTurnOff:
    def test_selfcheck_waiting_for_the_lock_honours_a_turn_off(self, isolated, monkeypatch):
        """自检线程排队等锁期间用户关掉联动：拿到锁后必须重算，不能再登记。

        时序是**确定**的：主线程先持锁（= 卸载事务窗口），自检线程走到加锁这一步
        才放行到断言；期间（同线程重入）完成卸载。旧实现没有锁也没有锁内重算，
        于是在这里把用户刚卸掉的插件又装回去并重新登记。
        """
        home, bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        # 随包换了内容 ⇒ 自检此刻会判「副本陈旧」
        (bundle / "index.js").write_text("export const apply = () => {}; // v2\n",
                                         encoding="utf-8")

        main_thread = threading.current_thread()
        entered = threading.Event()
        real_lock = bridge_install.locked_profile

        def lock_spy(profile_dir, *, timeout=None):
            if threading.current_thread() is not main_thread:
                entered.set()
            return real_lock(profile_dir, timeout=timeout)

        monkeypatch.setattr(bridge_install, "locked_profile", lock_spy)

        refreshed: list[list[str]] = []
        with bridge_install.locked_profile(profile):   # 主线程持锁 = 卸载事务窗口
            worker = threading.Thread(
                target=lambda: refreshed.append(DshMonitor.refresh_stale_bridge_installs()),
                daemon=True, name="dsh-bridge-selfcheck",
            )
            worker.start()
            assert entered.wait(60), "自检线程没有走到加锁这一步"
            # 用户在这个窗口里关掉联动（卸载：先清单后副本，同一线程重入同一把锁）
            assert DshMonitor.uninstall_bridge() is True
        worker.join(60)
        assert not worker.is_alive(), "自检线程没有收敛"

        data = manifest_of(profile)
        assert agent_link.DSH_PLUGIN_NAME not in (data.get("dependencies") or {})
        bundles = ((data.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        assert agent_link.DSH_PLUGIN_NAME not in bundles, "迟到的自检把登记写回去了"
        assert not installed_dir(profile).exists(), "迟到的自检把用户刚卸掉的副本装回来了"
        assert refreshed == [[]], refreshed

    def test_selfcheck_recomputes_staleness_after_waiting_for_the_lock(self, isolated, monkeypatch):
        """排队等锁期间别人已经把副本刷成当前构建：拿到锁后重算，不再重复装。"""
        home, bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True
        (bundle / "index.js").write_text("export const apply = () => {}; // v2\n",
                                         encoding="utf-8")

        main_thread = threading.current_thread()
        entered = threading.Event()
        real_lock = bridge_install.locked_profile

        def lock_spy(profile_dir, *, timeout=None):
            if threading.current_thread() is not main_thread:
                entered.set()
            return real_lock(profile_dir, timeout=timeout)

        copies: list[str] = []
        real_copy = bridge_install._copy_files

        def copy_spy(bundle_dir, stage, files):
            copies.append(str(stage))
            return real_copy(bundle_dir, stage, files)

        monkeypatch.setattr(bridge_install, "locked_profile", lock_spy)
        monkeypatch.setattr(bridge_install, "_copy_files", copy_spy)

        refreshed: list[list[str]] = []
        with bridge_install.locked_profile(profile):    # 主线程先持锁
            worker = threading.Thread(
                target=lambda: refreshed.append(DshMonitor.refresh_stale_bridge_installs()),
                daemon=True, name="dsh-bridge-selfcheck",
            )
            worker.start()
            assert entered.wait(60), "自检线程没有走到加锁这一步"
            # 抢占窗口里的另一个刷新（同线程重入同一把锁）把副本刷成 v2
            assert DshMonitor.refresh_stale_bridge_installs() == ["web"]
        worker.join(60)
        assert not worker.is_alive(), "自检线程没有收敛"

        assert len(copies) == 1, f"拿到锁后没重算陈旧度，重复装了一次：{copies}"
        assert refreshed == [[]], refreshed

    def test_selfcheck_never_re_registers_an_unregistered_profile(self, isolated):
        """清单里没有登记 = 用户没要它：自检连「修一半的副本」都不许做。

        残留副本 + 与随包不一致的旧内容，正好是「装到一半崩了」与「卸载崩了」两种
        长相里无法区分的那一面——自检只能按登记说话，宁可留着残留也不替用户装。
        """
        home, bundle = isolated
        profile = make_profile(home, deps={"dsh-other": "^1.0.0"})
        target = installed_dir(profile)
        target.mkdir(parents=True)
        shutil.copyfile(bundle / "package.json", target / "package.json")
        (target / "index.js").write_text("// old build\n", encoding="utf-8")
        before = (profile / "package.json").read_bytes()

        assert DshMonitor.bridge_install_stale() == []
        assert DshMonitor.refresh_stale_bridge_installs() == []

        assert (profile / "package.json").read_bytes() == before
        assert (target / "index.js").read_text(encoding="utf-8") == "// old build\n"


class TestInstallIntentLiveness:
    """Astra P1：安装线程只在 ``install_bridge`` **返回之后**才核 token。

    用户在这之间关掉联动（卸载已经把副本和登记删干净），那个早就排进队列的安装
    线程仍然会拿到 profile 锁、重新复制并重新登记——最终状态又回到「联动关着、
    插件装着」。修法是把「这次安装还算不算数」做成回调（``install_intent``），交给
    安装链在**每个 profile 的锁内、任何 sweep/复制/登记之前**问一次。
    """

    def test_cancelled_install_touches_nothing_at_all(self, isolated, monkeypatch):
        """意图已失效时连 sweep 都不许跑（更别说复制/登记）。"""
        home, _bundle = isolated
        profile = make_profile(home)
        before = (profile / "package.json").read_bytes()
        swept: list[str] = []
        copied: list[str] = []

        real_sweep = bridge_install._sweep_locked
        real_copy = bridge_install._copy_files
        monkeypatch.setattr(
            bridge_install, "_sweep_locked",
            lambda p: swept.append(str(p)) or real_sweep(p))
        monkeypatch.setattr(
            bridge_install, "_copy_files",
            lambda *a, **kw: copied.append(str(a[1])) or real_copy(*a, **kw))

        with agent_link.install_intent(lambda: True):
            ok, message = DshMonitor.install_bridge()

        assert ok is False, message
        assert "取消" in message, message
        assert swept == [] and copied == [], "意图已失效却仍然动了盘"
        assert not installed_dir(profile).exists()
        assert (profile / "package.json").read_bytes() == before

    def test_uninstall_finished_then_the_stale_install_gets_the_lock(self, isolated, monkeypatch):
        """确定性交错：卸载**先完成**，旧安装线程**后**拿到锁 —— 不许留下副本或登记。

        主线程先持锁（= 卸载事务窗口），旧安装线程走到加锁这一步才放行到断言；主线程
        在窗口里按 ``set_enabled`` 的顺序办「关闭」：先作废安装意图，再卸载。放锁后旧
        安装线程拿到锁，必须什么都不装。

        只断言「回调被丢弃」是不够的：真正的要求是**磁盘上既没有副本也没有登记**。
        """
        home, _bundle = isolated
        profile = make_profile(home)
        assert DshMonitor.install_bridge()[0] is True          # 联动开着，插件已装
        intent = {"issued": 1, "live": 1}                       # 模拟 _install_token

        def cancelled() -> bool:
            return intent["issued"] != intent["live"]

        main_thread = threading.current_thread()
        entered = threading.Event()
        real_lock = bridge_install.locked_profile

        def lock_spy(profile_dir, *, timeout=None):
            if threading.current_thread() is not main_thread:
                entered.set()
            return real_lock(profile_dir, timeout=timeout)

        monkeypatch.setattr(bridge_install, "locked_profile", lock_spy)

        results: list[tuple] = []

        def stale_install() -> None:
            with agent_link.install_intent(cancelled):
                results.append(DshMonitor.install_bridge())

        with bridge_install.locked_profile(profile):   # 主线程持锁 = 卸载事务窗口
            worker = threading.Thread(
                target=stale_install, daemon=True, name="dsh-bridge-install")
            worker.start()
            assert entered.wait(60), "旧安装线程没有走到加锁这一步"
            assert cancelled() is False, "前提：此时这次安装还算数"
            intent["live"] += 1                     # 关闭第一步：作废在途安装
            assert DshMonitor.uninstall_bridge() is True   # 关闭第二步：卸载
        worker.join(60)
        assert not worker.is_alive(), "旧安装线程没有收敛"

        # 真正的要求在磁盘上：既没有副本，也没有登记（不是"回调被丢了"就算数）
        assert not installed_dir(profile).exists(), "旧安装线程把副本装回来了"
        data = manifest_of(profile)
        assert agent_link.DSH_PLUGIN_NAME not in (data.get("dependencies") or {})
        bundles = ((data.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        assert agent_link.DSH_PLUGIN_NAME not in bundles, "旧安装线程把登记写回去了"
        assert results and results[0][0] is False, results
        assert "取消" in results[0][1], results[0]

    def test_a_live_intent_still_installs(self, isolated):
        """回调返回 False（意图仍有效）时安装照常完成——不是把回调当开关。"""
        home, _bundle = isolated
        profile = make_profile(home)

        with agent_link.install_intent(lambda: False):
            ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        assert (installed_dir(profile) / "index.js").is_file()
        assert (profile / "package.json").read_text(encoding="utf-8").count(
            agent_link.DSH_PLUGIN_NAME) >= 2

    def test_intent_does_not_leak_past_its_block(self, isolated):
        """意图只在那段上下文里有效：退出后（或别的线程里）安装照常进行。"""
        home, _bundle = isolated
        profile = make_profile(home)

        with agent_link.install_intent(lambda: True):
            assert agent_link.install_cancelled() is True
        assert agent_link.install_cancelled() is False

        seen: list[bool] = []
        with agent_link.install_intent(lambda: True):
            thread = threading.Thread(
                target=lambda: seen.append(agent_link.install_cancelled()), daemon=True)
            thread.start()
            thread.join(10)
        assert seen == [False], "意图串到别的线程去了"

        ok, message = DshMonitor.install_bridge()
        assert ok is True, message

    def test_cancelled_install_creates_no_profile_files(self, isolated):
        """没有 profile 的环境里意图已失效：连 initProfile 三件套都不许落盘。"""
        home, _bundle = isolated
        profile = home / "profiles" / "web"
        assert not profile.exists()

        with agent_link.install_intent(lambda: True):
            ok, message = DshMonitor.install_bridge()

        assert ok is False, message
        assert "取消" in message, message
        assert "补齐默认 web profile 失败" not in message, "取消被伪装成普通补建失败"
        for name in ("package.json", "cordis.patch.yml", "pnpm-workspace.yaml"):
            assert not (profile / name).exists(), f"取消后仍创建了 {name}"
        assert agent_link._real_profiles() == [], "取消后 profile 竟被识别出来了"

    def test_profile_bootstrap_waiting_for_the_lock_honours_a_turn_off(self, isolated, monkeypatch):
        """确定性交错：旧安装线程**等锁时**用户关掉联动 ── 拿到锁后不许补建 profile。

        这是本轮要闭合的那个洞：``_ensure_profile`` 原来只看「补不补得出来」，不看
        「还该不该装」。锁外那一跳（省掉连目录都不建）在这里已经通过了——主线程先
        持锁、旧线程走到加锁这一步才放行到断言，所以只有**锁内**那一跳能救。
        """
        home, _bundle = isolated
        profile = home / "profiles" / "web"
        intent = {"issued": 1, "live": 1}

        def cancelled() -> bool:
            return intent["issued"] != intent["live"]

        main_thread = threading.current_thread()
        entered = threading.Event()
        real_lock = bridge_install.locked_profile

        def lock_spy(profile_dir, *, timeout=None):
            if threading.current_thread() is not main_thread:
                entered.set()
            return real_lock(profile_dir, timeout=timeout)

        monkeypatch.setattr(bridge_install, "locked_profile", lock_spy)

        results: list[tuple] = []

        def stale_install() -> None:
            with agent_link.install_intent(cancelled):
                results.append(DshMonitor.install_bridge())

        with bridge_install.locked_profile(profile):   # 主线程持锁 = 卸载事务窗口
            worker = threading.Thread(
                target=stale_install, daemon=True, name="dsh-bridge-install")
            worker.start()
            assert entered.wait(60), "旧安装线程没有走到加锁这一步"
            assert cancelled() is False, "前提：此刻这次安装还算数（锁外那一跳已放行）"
            intent["live"] += 1                     # 关闭第一步：作废在途安装
            assert DshMonitor.uninstall_bridge() is True   # 关闭第二步：卸载
        worker.join(60)
        assert not worker.is_alive(), "旧安装线程没有收敛"

        # 磁盘上没有 initProfile 三件套，也没有任何被识别成 profile 的目录
        for name in ("package.json", "cordis.patch.yml", "pnpm-workspace.yaml"):
            assert not (profile / name).exists(), f"迟到的安装仍创建了 {name}"
        assert agent_link._real_profiles() == []
        assert results and results[0][0] is False, results
        assert "取消" in results[0][1], results[0]

    def test_live_intent_still_bootstraps_a_fresh_profile(self, isolated):
        """意图仍有效时全新用户照旧拿到默认 web profile（不是把补建关掉）。"""
        home, _bundle = isolated
        profile = home / "profiles" / "web"
        assert not profile.exists()

        with agent_link.install_intent(lambda: False):
            ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        for name in ("package.json", "cordis.patch.yml", "pnpm-workspace.yaml"):
            assert (profile / name).is_file(), f"有效路径少了 {name}"
        assert (installed_dir(profile) / "index.js").is_file()
        assert agent_link.DSH_PLUGIN_NAME in manifest_of(profile)["dsh"]["profile"][
            "bundles"]


# ------------------------------------------ 13. 脏清单：拒绝修改、可见失败
def write_manifest_raw(profile: Path, payload) -> bytes:
    """把 profile 清单写成给定内容，返回写入后的字节（断言「一个字节都没改」用）。"""
    text = payload if isinstance(payload, str) else (
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    manifest = profile / "package.json"
    manifest.write_text(text, encoding="utf-8")
    return manifest.read_bytes()


class TestDirtyManifest:
    """合法 JSON 但不是我们能安全改的形状：一律拒绝，绝不覆盖用户文件。

    旧实现在这些形状上要么``AttributeError``炸进后台线程（``[]`` / ``dsh: []`` /
    ``dsh.profile: []``），要么把用户的 ``dependencies`` 悄悄换成空对象再写回去。
    """

    @pytest.mark.parametrize("payload,label", [
        ([], "顶层是 JSON 数组"),
        ({"dependencies": ["keep-me"]}, "dependencies 是数组"),
        ({"dependencies": {"keep-me": "^1.0.0"}, "dsh": ["weird"]}, "dsh 是数组"),
        ({"dependencies": {}, "dsh": {"profile": ["web"]}}, "dsh.profile 是数组"),
        ({"dependencies": {}, "dsh": {"profile": {"bundles": "@dsh-pet/bridge"}}},
         "dsh.profile.bundles 是字符串"),
    ])
    def test_install_refuses_and_never_writes(self, isolated, payload, label):
        home, _bundle = isolated
        profile = make_profile(home)
        before = write_manifest_raw(profile, payload)

        ok, message = DshMonitor.install_bridge()

        assert ok is False, f"{label}：脏清单不该被当成成功"
        assert "package.json" in message, f"{label}：失败必须点名文件 —— {message}"
        assert (profile / "package.json").read_bytes() == before, \
            f"{label}：用户文件被改写了"
        assert not installed_dir(profile).exists(), \
            f"{label}：清单不可安全改时不许先装半截副本"

    def test_uninstall_refuses_and_keeps_everything(self, isolated):
        """清单改不了就既不能删登记、也不能先删副本（否则留下解析不到的 bundles）。"""
        home, bundle = isolated
        profile = make_profile(home, deps={agent_link.DSH_PLUGIN_NAME: f"link:{bundle}"},
                               bundles=[agent_link.DSH_PLUGIN_NAME])
        assert DshMonitor.install_bridge()[0] is True
        before = write_manifest_raw(profile, {"dependencies": ["keep-me"]})

        assert DshMonitor.uninstall_bridge() is False

        assert (profile / "package.json").read_bytes() == before
        assert (installed_dir(profile) / "index.js").is_file(), "清单没删成就先删了副本"

    def test_explicit_null_fields_are_treated_as_absent(self, isolated):
        """显式 ``null`` 不是「用户写了别的东西」：按缺字段处理，装完补出来。

        与「非对象/非数组就拒绝」是两件事：``null`` 不承载任何内容，而数组/字符串
        承载了（那些一律拒绝，见上）。
        """
        home, bundle = isolated
        profile = make_profile(home)
        write_manifest_raw(profile, {"dependencies": None, "dsh": None})

        ok, message = DshMonitor.install_bridge()

        assert ok is True, message
        data = manifest_of(profile)
        assert data["dependencies"][agent_link.DSH_PLUGIN_NAME] == f"link:{bundle}"
        assert agent_link.DSH_PLUGIN_NAME in data["dsh"]["profile"]["bundles"]
        assert (installed_dir(profile) / "index.js").is_file()

    def test_uninstall_fails_when_the_manifest_is_untrustworthy_even_without_a_copy(self, isolated):
        """清单存在但不可信 = 明确失败，**不论副本在不在**。

        「没有副本可删」不等于「卸载成功」：我们读不出清单里有没有登记，报成功就是
        对用户撒谎（联动关着、dsh 侧可能还挂着一条解析不到的 bundles 项）。
        """
        home, _bundle = isolated
        profile = make_profile(home)          # 干净状态：没有副本、没有登记
        before = write_manifest_raw(profile, {"dependencies": ["keep-me"]})

        assert DshMonitor.uninstall_bridge() is False   # 不许「没副本就当成功」

        assert DshMonitor.uninstall_bridge() is False   # 再来一次也一样，不是一次性
        assert (profile / "package.json").read_bytes() == before
        assert not installed_dir(profile).exists()

    def test_uninstall_fails_on_a_corrupt_manifest_without_a_copy(self, isolated):
        home, _bundle = isolated
        profile = make_profile(home)
        before = write_manifest_raw(profile, "{ not json")

        assert DshMonitor.uninstall_bridge() is False
        assert (profile / "package.json").read_bytes() == before

    def test_uninstall_is_idempotent_only_when_the_manifest_is_really_absent(self, isolated):
        """清单**确实缺失**才谈得上幂等成功（读不到 ≠ 读不懂，两者不能混）。"""
        home, _bundle = isolated
        profile = make_profile(home)
        (profile / "package.json").unlink()

        ok, detail = DshMonitor._uninstall_bridge_profile(profile)

        assert ok is True, detail
        assert detail == ""

    def test_a_dirty_profile_does_not_block_the_others(self, isolated):
        """坏 profile 只坏它自己：别的 profile 照常装好，失败信息点名那一个。"""
        home, _bundle = isolated
        good = make_profile(home, name="web")
        bad = make_profile(home, name="cli")
        write_manifest_raw(bad, [])

        ok, message = DshMonitor.install_bridge()

        assert ok is False
        assert "cli" in message and "package.json" in message, message
        assert (installed_dir(good) / "index.js").is_file(), "好 profile 被坏 profile 拖累"
        assert not installed_dir(bad).exists()

    def test_selfcheck_survives_a_dirty_manifest_and_says_so(self, isolated, caplog):
        """后台自检：不抛异常、不动用户文件，但要把失败写进日志（可见失败）。"""
        home, _bundle = isolated
        profile = make_profile(home, deps={agent_link.DSH_PLUGIN_NAME: "link:W:/gone"},
                               bundles=[agent_link.DSH_PLUGIN_NAME])
        target = installed_dir(profile)
        target.mkdir(parents=True)
        (target / "index.js").write_text("// half\n", encoding="utf-8")
        before = write_manifest_raw(profile, [])

        with caplog.at_level("WARNING"):
            assert DshMonitor.refresh_stale_bridge_installs() == []
            stale = DshMonitor.bridge_install_stale()

        assert (profile / "package.json").read_bytes() == before
        assert (target / "index.js").read_text(encoding="utf-8") == "// half\n"
        assert isinstance(stale, list)
        hits = [r.getMessage() for r in caplog.records
                if "package.json" in r.getMessage() or "清单" in r.getMessage()]
        assert hits, "脏清单没留下任何可见失败（用户只看到「联动开着但没反应」）"

    def test_selfcheck_never_raises_on_any_dirty_shape(self, isolated):
        """四种脏形状都不许把异常抛到后台线程外面。"""
        home, _bundle = isolated
        profile = make_profile(home)
        for payload in ([], {"dsh": []}, {"dsh": {"profile": []}},
                        {"dependencies": []}):
            write_manifest_raw(profile, payload)
            DshMonitor.bridge_install_stale()          # 不许抛
            assert DshMonitor.refresh_stale_bridge_installs() == []
            assert not installed_dir(profile).exists()


# ------------------------------------------------------- 仓库内置件自身的守卫
class TestRepoBundle:
    def test_repo_bundle_passes_verification(self):
        """仓库里的 integrations/dsh-pet-bridge 必须本身就是可离线安装的（零依赖）。"""
        bundle = REPO_ROOT / "integrations" / "dsh-pet-bridge"
        verdict = bridge_install.verify_bundle(bundle)
        assert verdict.ok, verdict.problems

    def test_repo_bundle_declares_no_runtime_dependency(self):
        """生产依赖随包预打包 = 插件自己一个运行时依赖都不许有。"""
        manifest = json.loads(
            (REPO_ROOT / "integrations" / "dsh-pet-bridge" / "package.json").read_text("utf-8")
        )
        for field in ("dependencies", "peerDependencies", "optionalDependencies",
                      "bundledDependencies"):
            assert not manifest.get(field), f"{field} 必须为空（离线安装不装依赖）：{manifest.get(field)}"

    def test_digest_manifest_is_not_committed_stale(self):
        """源码树不带摘要清单（它由构建生成）：带了就说明有人手写并会过期。"""
        assert not (REPO_ROOT / "integrations" / "dsh-pet-bridge"
                    / bridge_install.DIGEST_FILE).exists()
