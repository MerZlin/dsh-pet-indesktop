# -*- coding: utf-8 -*-
"""fix_bridge_bundle.py 的冒烟路径回归（Build Linux/macOS CI 红）。

故障：CI 工作流以 `--dist dist`（相对路径）调 scripts/build_linux.sh /
build_macos.sh，透传到 fix_bridge_bundle.py --app-dir dist/<name>；
脚本随后 subprocess.run([node, smoke], cwd=dst_bridge) 把**相对** smoke
路径交给 node，node 相对自己的 cwd（= dst_bridge）再拼一次，路径双重嵌套：
  dist/<app>/_internal/integrations/dsh-pet-bridge/dist/<app>/_internal/...
  integrations/dsh-pet-bridge/verify_import.mjs
→ "Cannot find module"，Linux/macOS 构建红（Windows 走 build_onedir.ps1
的绝对路径实现，不受影响）。

修复：main() 入口把 --app-dir 归一为绝对路径（其下游 dst_bridge/smoke/
node_modules 清理路径全部随之绝对化）。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "fix_bridge_bundle", REPO / "scripts" / "fix_bridge_bundle.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_bundle(tmp_path: Path) -> Path:
    """构造最小合法 dist 产物结构（零依赖 bridge 副本）。

    形状必须能通过运行时的 `bridge_install.verify_bundle`——构建门禁与安装端
    用的是同一套判据（写摘要清单那一步会真的调用它）。
    """
    bridge = (tmp_path / "dist" / "app" / "_internal"
              / "integrations" / "dsh-pet-bridge")
    bridge.mkdir(parents=True)
    (bridge / "package.json").write_text(json.dumps({
        "name": "@dsh-pet/bridge",
        "version": "0.2.0",
        "private": True,
        "files": ["index.js", "cordis.patch.yml"],
        "dsh": {"bundle": {"patch": "./cordis.patch.yml"}},
    }), encoding="utf-8")
    (bridge / "index.js").write_text("export const apply = () => {};\n", encoding="utf-8")
    (bridge / "cordis.patch.yml").write_text(
        "- insert:\n    - id: dsh-pet-bridge\n      name: '@dsh-pet/bridge'\n",
        encoding="utf-8",
    )
    (bridge / "verify_import.mjs").write_text("// smoke\n", encoding="utf-8")
    return tmp_path / "dist" / "app"


def _run_main(mod, monkeypatch, argv, captured):
    monkeypatch.setattr(sys, "argv", ["fix_bridge_bundle.py", *argv])
    monkeypatch.setattr(mod.shutil, "which", lambda name: "/usr/bin/node")

    def fake_run(cmd, cwd=None, **kwargs):
        captured.append((list(cmd), cwd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    return mod.main()


def test_relative_app_dir_smoke_path_is_absolute(tmp_path, monkeypatch):
    """相对 --app-dir（CI 形态）：传给 node 的冒烟脚本必须是存在的绝对路径。"""
    mod = _load_module()
    app_dir = _make_bundle(tmp_path)
    monkeypatch.chdir(tmp_path)
    captured = []
    assert _run_main(mod, monkeypatch, ["--app-dir", os.path.relpath(app_dir)], captured) == 0
    assert captured, "冒烟应被调用（node 可用时）"
    smoke_argv, _cwd = captured[0]
    assert os.path.isabs(smoke_argv[1])
    assert os.path.exists(smoke_argv[1])


def test_absolute_app_dir_smoke_path_unchanged(tmp_path, monkeypatch):
    """绝对 --app-dir（本地默认形态）：行为不变。"""
    mod = _load_module()
    app_dir = _make_bundle(tmp_path)
    monkeypatch.chdir(tmp_path)
    captured = []
    assert _run_main(mod, monkeypatch, ["--app-dir", str(app_dir)], captured) == 0
    smoke_argv, _cwd = captured[0]
    assert os.path.isabs(smoke_argv[1])
    assert os.path.exists(smoke_argv[1])


def test_digest_manifest_is_written_and_verifies(tmp_path, monkeypatch):
    """构建产物自带摘要清单，且能通过**运行时安装器**的校验。

    安装端（bridge_install）见到 bundle-digests.json 就逐文件比对：清单缺失、
    覆盖不全或摘要不符都判「损坏」并拒装。所以构建这一步必须写出它，并且用
    同一套校验器复验——用户机器上才不会再遇到「构建出来就装不上」。
    """
    mod = _load_module()
    app_dir = _make_bundle(tmp_path)
    monkeypatch.chdir(tmp_path)
    captured = []
    assert _run_main(mod, monkeypatch, ["--app-dir", str(app_dir)], captured) == 0

    bridge = (app_dir / "_internal" / "integrations" / "dsh-pet-bridge")
    digests = json.loads((bridge / mod.DIGEST_FILE).read_text(encoding="utf-8"))
    assert set(digests) == {"package.json", "index.js", "cordis.patch.yml"}, digests

    from pet.agent_link import bridge_install

    assert bridge_install.verify_bundle(bridge).ok
    # 改一个字节就判损坏：这是安装端信任的判据
    (bridge / "index.js").write_text("// tampered\n", encoding="utf-8")
    assert not bridge_install.verify_bundle(bridge).ok


def test_missing_declared_file_fails_the_build(tmp_path, monkeypatch):
    """dist 副本缺文件时构建必须红，而不是带着残包出厂。"""
    mod = _load_module()
    app_dir = _make_bundle(tmp_path)
    (app_dir / "_internal" / "integrations" / "dsh-pet-bridge" / "cordis.patch.yml").unlink()
    monkeypatch.chdir(tmp_path)
    captured = []
    assert _run_main(mod, monkeypatch, ["--app-dir", str(app_dir)], captured) == 1
