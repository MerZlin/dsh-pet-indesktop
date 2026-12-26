# -*- coding: utf-8 -*-
"""随包分发的 Rust Harness（`pet-harness`）——打包与门禁面测试（R6）。

本文件只覆盖**打包**这一面：二进制怎么进包、凭什么证明"这就是构建出来的那一份"、
许可怎么随包、以及三端构建脚本有没有真的接上。协议/投影/客户端的判定在
``tests/test_harness_client_*.py`` 与 harness 仓库的 Rust 测试里，这里一个字节都不碰。

为什么这层必须单独钉住：``pet/harness_client/locate.py`` 的搜索顺序是
「打包形态 → 开发树 → PATH」。开发机的 ``target/release`` 永远在，所以**没随包的包**
在本机也"能用"，到用户机器才变成"引擎不可用"——源码测试全绿、启动冒烟也看不到。
四类断言：

1. **落点契约只有一份**：构建辅助脚本的落点/清单/许可文件名来自
   ``pet.harness_client.locate``，产物里真的能被 ``locate`` 找到并校验；
2. **门有牙**：动态依赖门对"动态 CRT / 非系统 DLL"必须非零退出，清单哈希对不上
   必须非零退出——门在管线里唯一的作用就是拦住不对的那一份；
3. **构建接线**：三端脚本都在 PyInstaller 之前构建+过门、都 ``--add-data`` 到
   ``bin``、都在**产物里**再验一次，
   macOS 的落点排在 ``codesign`` 之前；
4. **动态导入清单**（R2 遗留缺口）：Harness 接线层两个惰性模块必须在 chat 变体的
   ``--hidden-import`` 里，否则冻结包第一次开引擎/列 Harness 会话就 ModuleNotFoundError。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_harness_bundle.py"
BUILD_PS1 = ROOT / "scripts" / "build_onedir.ps1"
BUILD_LINUX = ROOT / "scripts" / "build_linux.sh"
BUILD_MACOS = ROOT / "scripts" / "build_macos.sh"
DYNAMIC_HIDDEN = ROOT / "scripts" / "dynamic_hidden_imports.py"

from pet.harness_client import locate as locate_mod  # noqa: E402  —— 落点契约的唯一真相源


def load_helper():
    """把构建辅助脚本当模块加载（它自己会 import 产品的 locate 契约）。"""
    spec = importlib.util.spec_from_file_location("build_harness_bundle", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load_helper()


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, cwd=str(cwd or ROOT), check=False,
    )


# --------------------------------------------------------------------------- 一、落点契约


class TestLandingContractHasOneTruth:
    def test_helper_takes_the_landing_from_the_product_locate(self):
        """构建脚本不许写第二份落点/文件名：四个常量都必须就是 locate 里那一份。"""
        assert helper.PACKAGE_BIN_DIR == locate_mod.PACKAGE_BIN_DIR
        assert helper.MANIFEST_NAME == locate_mod.MANIFEST_NAME
        assert helper.NOTICE_NAME == locate_mod.NOTICE_NAME
        assert helper.LICENSES_NAME == locate_mod.LICENSES_NAME
        assert helper.SOURCE_MANIFEST_NAME == locate_mod.SOURCE_MANIFEST_NAME
        assert helper.BINARY_NAME == locate_mod.binary_name()

    def test_locate_looks_at_the_landing_the_helper_writes(self):
        patterns = locate_mod.packaged_patterns()
        expected = f"<meipass>/{locate_mod.PACKAGE_BIN_DIR}/{locate_mod.binary_name()}"
        assert expected in patterns, patterns
        assert "<meipass>/resources/bin/" not in "".join(patterns) or locate_mod.PACKAGE_BIN_DIR == "bin"

    def test_meipass_resolution_matches_the_two_packaging_shapes(self, tmp_path):
        onedir = tmp_path / "dsh-pet-standalone-webm-chat"
        (onedir / "_internal" / "bin").mkdir(parents=True)
        assert helper.meipass_dir(onedir) == onedir / "_internal"

        app = tmp_path / "dsh-pet.app"
        (app / "Contents" / "MacOS").mkdir(parents=True)
        assert helper.meipass_dir(app) == app / "Contents" / "Frameworks"

        junk = tmp_path / "not-a-bundle"
        junk.mkdir()
        with pytest.raises(helper.GateFailure):
            helper.meipass_dir(junk)


# --------------------------------------------------------------------------- 二、门有牙


def _write_pe(path: Path, imports: list[str]) -> Path:
    """写一个最小 PE32+：只有文件头、一个 .idata 段与给定导入 DLL 名。

    门只读这些结构（DOS 头 → PE 签名 → 可选头的数据目录[1] → 导入描述符 → DLL 名），
    所以这里按同样的结构造，"门能不能拦住"才不是靠 monkeypatch 造出来的假象。
    """
    section_rva = 0x1000
    section_raw = 0x400
    descriptors = b""
    names_blob = b""
    name_offsets: list[int] = []
    for name in imports:
        name_offsets.append(len(names_blob))
        names_blob += name.encode("ascii") + b"\0"
    descriptors_size = 20 * (len(imports) + 1)
    for offset in name_offsets:
        name_rva = section_rva + descriptors_size + offset
        descriptors += struct.pack("<IIIII", 0, 0, 0, name_rva, 0)
    descriptors += b"\0" * 20
    body = descriptors + names_blob

    dos = bytearray(0x40)
    dos[0:2] = b"MZ"
    struct.pack_into("<I", dos, 0x3C, 0x40)
    coff = struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, 0xF0, 0x22)
    optional = bytearray(0xF0)
    struct.pack_into("<H", optional, 0, 0x20B)
    struct.pack_into("<I", optional, 0x70 + 8, section_rva)  # 数据目录[1] = 导入表 RVA
    section = struct.pack(
        "<8sIIIIIIHHI", b".idata", len(body), section_rva, 0x400, section_raw, 0, 0, 0, 0, 0x40000040
    )
    payload = bytearray(b"PE\0\0" + coff + bytes(optional) + section)
    blob = bytes(dos) + payload
    blob += b"\0" * (section_raw - len(blob))
    blob += body
    path.write_bytes(blob)
    return path


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="PE 结构只为 Windows 产物定义")
class TestDynamicGateHasTeeth:
    def test_system_imports_pass(self, tmp_path):
        binary = _write_pe(tmp_path / "ok.exe", ["KERNEL32.dll", "api-ms-win-core-synch-l1-2-0.dll"])
        evidence = helper.dynamic_gate(binary)
        assert evidence["crtStatic"] is True
        assert "KERNEL32.dll" in evidence["imports"]

    def test_dynamic_crt_is_rejected(self, tmp_path):
        """+crt-static 丢了就是这个症状：用户机器没装 VC++ 运行库时直接缺 DLL。"""
        binary = _write_pe(tmp_path / "crt.exe", ["KERNEL32.dll", "VCRUNTIME140.dll"])
        with pytest.raises(helper.GateFailure) as error:
            helper.dynamic_gate(binary)
        assert "动态 CRT" in str(error.value)
        assert "VCRUNTIME140.dll" in str(error.value)

    def test_foreign_dll_is_rejected(self, tmp_path):
        """包外才有的 DLL 必须随包分发或静态链接：不是系统库就一律失败。"""
        binary = _write_pe(tmp_path / "foreign.exe", ["KERNEL32.dll", "some_sdk_runtime.dll"])
        with pytest.raises(helper.GateFailure) as error:
            helper.dynamic_gate(binary)
        assert "some_sdk_runtime.dll" in str(error.value)

    def _package_release_binary(self) -> Path | None:
        """独立打包构建的落点（按 helper 的常量拼），本机没有就 ``None``。

        **不读** ``PET_HARNESS_BIN``：那是协议测试指向开发构建的开关，而 ``target/debug``
        带动态 CRT 正是它的正常形态。拿它当发布包取样，等于把两种二进制混成同一份证据。
        """
        source = Path(os.environ.get("PET_HARNESS_SOURCE", "D:/dsh-pet-4.5/worktrees/harness-4.5"))
        candidate = source / helper.PACKAGE_TARGET_SUBDIR / "release" / helper.BINARY_NAME
        return candidate if candidate.is_file() else None

    def test_pe_parser_reads_the_real_binary(self):
        """真二进制（本机的独立打包构建）必须只有系统 DLL——解析器不是只对造的样本有效。"""
        binary = self._package_release_binary()
        if binary is None:
            pytest.skip("本机没有打包形态的 pet-harness.exe（未构建），解析器只由上面的样本覆盖")
        imports = helper.pe_imports(binary)
        assert imports, "真二进制的导入表不该是空的"
        assert not [name for name in imports if helper.WINDOWS_REJECTED_IMPORTS.match(
            name.lower()[:-4] if name.lower().endswith(".dll") else name.lower())], imports

    def test_package_sampling_ignores_the_protocol_override(self, tmp_path, monkeypatch):
        """override 指向开发构建时，发布包取样仍只取独立打包构建，不跟着 override 走。"""
        source = tmp_path / "harness-4.5"
        package = source / helper.PACKAGE_TARGET_SUBDIR / "release" / helper.BINARY_NAME
        package.parent.mkdir(parents=True)
        _write_pe(package, ["KERNEL32.dll", "api-ms-win-core-synch-l1-2-0.dll"])
        dev = tmp_path / "dev-tree" / helper.BINARY_NAME
        dev.parent.mkdir(parents=True)
        _write_pe(dev, ["KERNEL32.dll", "VCRUNTIME140.dll"])
        monkeypatch.setenv("PET_HARNESS_SOURCE", str(source))
        monkeypatch.setenv(locate_mod.ENV_BIN, str(dev))

        with pytest.raises(helper.GateFailure):
            helper.dynamic_gate(dev)  # 这一份确实是动态 CRT：取样选中它，上面那条断言必然红
        chosen = self._package_release_binary()
        assert chosen == package
        assert helper.dynamic_gate(chosen)["crtStatic"] is True

    def test_a_package_build_with_dynamic_crt_is_still_rejected(self, tmp_path, monkeypatch):
        """只换了取样入口，门一点没松：打包构建自己带动态 CRT 时仍然必须失败。"""
        source = tmp_path / "harness-4.5"
        package = source / helper.PACKAGE_TARGET_SUBDIR / "release" / helper.BINARY_NAME
        package.parent.mkdir(parents=True)
        _write_pe(package, ["KERNEL32.dll", "VCRUNTIME140.dll"])
        monkeypatch.setenv("PET_HARNESS_SOURCE", str(source))
        monkeypatch.delenv(locate_mod.ENV_BIN, raising=False)

        chosen = self._package_release_binary()
        assert chosen == package
        with pytest.raises(helper.GateFailure) as error:
            helper.dynamic_gate(chosen)
        assert "动态 CRT" in str(error.value)
        assert "VCRUNTIME140.dll" in str(error.value)


class TestGateSubprocessTeeth:
    def test_gate_rejects_a_non_binary(self, tmp_path):
        fake = tmp_path / "pet-harness.exe"
        fake.write_bytes(b"not a binary at all")
        result = _run("gate", "--binary", str(fake))
        assert result.returncode == 3, result.stderr
        assert "FAIL" in result.stderr

    def test_gate_rejects_a_missing_binary(self, tmp_path):
        result = _run("gate", "--binary", str(tmp_path / "nope.exe"))
        assert result.returncode == 3
        assert "不存在" in result.stderr

    def test_verify_rejects_a_bundle_without_the_harness(self, tmp_path):
        """没有随包就是"没随带 harness"——不许因为开发树里有一份就当作通过。"""
        app = tmp_path / "dsh-pet-standalone-webm-chat"
        (app / "_internal").mkdir(parents=True)
        result = _run("verify", "--app-dir", str(app))
        assert result.returncode == 3
        assert "没有随带 harness" in result.stderr

    def test_verify_rejects_a_tampered_binary(self, tmp_path):
        app = tmp_path / "bundle"
        bindir = app / "_internal" / locate_mod.PACKAGE_BIN_DIR
        bindir.mkdir(parents=True)
        binary = bindir / locate_mod.binary_name()
        binary.write_bytes(b"x" * 4096)
        (bindir / locate_mod.MANIFEST_NAME).write_text(json.dumps({
            "schemaVersion": helper.MANIFEST_SCHEMA_VERSION,
            "version": "0.1.0",
            "target": "x86_64-windows",
            "sha256": "0" * 64,
            "size": 4096,
            "files": {
                "notice": f"{locate_mod.PACKAGE_BIN_DIR}/{locate_mod.NOTICE_NAME}",
                "licenses": f"{locate_mod.PACKAGE_BIN_DIR}/{locate_mod.LICENSES_NAME}",
            },
        }), encoding="utf-8")
        (bindir / locate_mod.NOTICE_NAME).write_text("notice", encoding="utf-8")
        (bindir / locate_mod.LICENSES_NAME).write_text("licenses", encoding="utf-8")
        result = _run("verify", "--app-dir", str(app))
        assert result.returncode == 3
        assert "哈希不一致" in result.stderr

    def test_no_build_requires_a_staged_copy(self, tmp_path):
        result = _run("stage", "--no-build", "--staging", str(tmp_path / "empty"),
                      "--app-dir", str(tmp_path / "app"))
        assert result.returncode == 3
        assert "--no-build" in result.stderr


class TestIsolatedEnvironmentProof:
    def test_path_entries_with_rust_tools_are_dropped(self, tmp_path, monkeypatch):
        """“不依赖系统 Rust”是可被判定的：把带 cargo/rustc 的目录剔掉再跑。"""
        rust_dir = tmp_path / "cargo-bin"
        rust_dir.mkdir()
        (rust_dir / ("cargo.exe" if os.name == "nt" else "cargo")).write_text("", encoding="utf-8")
        keep_dir = tmp_path / "other"
        keep_dir.mkdir()
        monkeypatch.setenv("PATH", os.pathsep.join([str(rust_dir), str(keep_dir)]))
        monkeypatch.setenv("CARGO_HOME", str(tmp_path / "cargo-home"))
        env, evidence = helper.isolated_env()
        assert str(rust_dir) in evidence["pathEntriesRemoved"]
        assert str(rust_dir) not in env["PATH"].split(os.pathsep)
        assert str(keep_dir) in env["PATH"].split(os.pathsep)
        assert "CARGO_HOME" not in env
        assert "CARGO_HOME" in evidence["variablesDropped"]


# --------------------------------------------------------------------------- 三、构建接线


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class TestWindowsBuildWiring:
    def test_skip_build_cannot_stamp_the_current_source_tree(self):
        text = _text(BUILD_PS1)
        preflight = text.split("Set-Location $root", 1)[0]
        assert "\nif ($SkipBuild) {\n    throw " in preflight
        assert "source_manifest.py write --root $root" in text

    def test_stage_runs_before_pyinstaller(self):
        text = _text(BUILD_PS1)
        assert "scripts\\build_harness_bundle.py stage" in text
        assert text.index("build_harness_bundle.py stage") < text.index("python -m PyInstaller")

    def test_staging_dir_is_added_to_the_bundle(self):
        """``--add-data`` 的目标必须就是 locate 的打包落点（bin）。"""
        text = _text(BUILD_PS1)
        assert '--add-data "$harnessStaging;bin"' in text
        assert locate_mod.PACKAGE_BIN_DIR == "bin"

    def test_stage_failure_aborts_the_build(self):
        text = _text(BUILD_PS1)
        call = text.index("python scripts\\build_harness_bundle.py stage")
        block = text[call:text.index("Write-Host", text.index("throw", call))]
        assert "$LASTEXITCODE" in block and "throw" in block

    def test_bundle_is_verified_after_the_build(self):
        """产物侧独立校验，不能把暂存目录的校验当成产物的校验。"""
        text = _text(BUILD_PS1)
        assert text.count("build_harness_bundle.py stage") == 2, "构建侧 + 产物侧，两道"
        assert "--no-build --app-dir $appDir" in text
        post = text.index("--no-build --app-dir $appDir")
        assert post > text.index("python -m PyInstaller")
        assert post < text.index("[smoke] Launching")

    def test_bundle_is_verified_after_the_slim(self):
        """瘦身是最后一批会删文件的动作：校验排在它前面就管不住"瘦身把引擎删了"。"""
        text = _text(BUILD_PS1)
        post = text.index("--no-build --app-dir $appDir")
        assert post > text.index("scripts\\slim_bundle.py --app-dir $appDir")
        assert post < text.index("check_bundle_encoding.py --dir")

    def test_placement_is_not_inside_the_skip_slim_block(self):
        """``-SkipSlim`` 只该跳过瘦身，不该顺带跳过引擎落点与校验。"""
        text = _text(BUILD_PS1)
        slim = text.index('if (-not $SkipSlim) {')
        closing = text.index("\n}\n", slim)
        post = text.index("--no-build --app-dir $appDir")
        assert post > closing, "落点/校验被放进了 -SkipSlim 块里：-SkipSlim 会连引擎一起跳过"

    def test_documented_in_the_build_description(self):
        assert "build_harness_bundle.py" in _text(BUILD_PS1).split("param(", 1)[0]


class TestShellBuildWiring:
    @pytest.mark.parametrize("script", [BUILD_LINUX, BUILD_MACOS])
    def test_shell_scripts_stage_before_pyinstaller(self, script):
        text = _text(script)
        assert "scripts/build_harness_bundle.py stage" in text
        assert text.index("build_harness_bundle.py stage") < text.index("m PyInstaller")

    @pytest.mark.parametrize("script", [BUILD_LINUX, BUILD_MACOS])
    def test_shell_scripts_add_the_staging_dir_to_bin(self, script):
        assert '--add-data "$HARNESS_STAGING:bin"' in _text(script)

    @pytest.mark.parametrize("script", [BUILD_LINUX, BUILD_MACOS])
    def test_shell_scripts_verify_the_bundle_after_the_build(self, script):
        text = _text(script)
        assert text.count("build_harness_bundle.py stage") == 2
        assert "--no-build --app-dir" in text

    def test_macos_places_the_harness_before_codesign(self):
        """签名之后再改 .app 内容会让签名失效：落点必须排在 codesign 之前。"""
        text = _text(BUILD_MACOS)
        assert text.index("--no-build --app-dir") < text.index("codesign --force --deep")


class TestStagedArtifactsWhenBuilt:
    """暂存目录存在时（本机跑过 stage）逐项核对产物形状；没有就跳过并写明原因。"""

    STAGING = ROOT / "build" / "harness-bundle"
    REASON = "本机没有 build/harness-bundle（未跑过 stage）：形状断言跳过"

    @pytest.mark.skipif(not (ROOT / "build" / "harness-bundle" / "pet-harness.manifest.json").is_file(),
                        reason=REASON)
    def test_manifest_matches_the_binary(self):
        staging = self.STAGING
        binary = staging / helper.BINARY_NAME
        manifest = json.loads((staging / helper.MANIFEST_NAME).read_text(encoding="utf-8"))
        assert manifest["schemaVersion"] == helper.MANIFEST_SCHEMA_VERSION
        assert manifest["sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
        assert manifest["size"] == binary.stat().st_size
        assert manifest["binary"] == f"{locate_mod.PACKAGE_BIN_DIR}/{helper.BINARY_NAME}"
        assert manifest["files"]["notice"] == f"{locate_mod.PACKAGE_BIN_DIR}/{locate_mod.NOTICE_NAME}"
        assert manifest["files"]["licenses"] == f"{locate_mod.PACKAGE_BIN_DIR}/{locate_mod.LICENSES_NAME}"
        assert manifest["dynamicImports"], "导入表必须记进清单"
        # Cargo.lock 摘要不再抄在版本清单里（一处真相 → 源清单）；见下一条方法。

    @pytest.mark.skipif(
        not (ROOT / "build" / "harness-bundle" / locate_mod.SOURCE_MANIFEST_NAME).is_file(),
        reason="暂存目录是加源清单之前的（重跑 stage 后覆盖）：源清单断言跳过",
    )
    def test_the_staged_source_manifest_matches_the_manifest_pointer(self):
        """版本清单只指源清单：落点、树摘要、Cargo.lock 摘要必须对得上同一棵树。"""
        from scripts import source_manifest

        staging = self.STAGING
        manifest = json.loads((staging / helper.MANIFEST_NAME).read_text(encoding="utf-8"))
        document = source_manifest.verify_manifest(staging / locate_mod.SOURCE_MANIFEST_NAME)
        declared = manifest["source"]["sourceManifest"]
        assert declared["path"] == f"{locate_mod.PACKAGE_BIN_DIR}/{locate_mod.SOURCE_MANIFEST_NAME}"
        assert declared["treeSha256"] == document["treeSha256"]
        assert declared["fileCount"] == document["fileCount"]
        assert document["lockfiles"]["Cargo.lock"], "Cargo.lock 摘要必须记在源清单里"
        assert "commit" not in json.dumps(manifest["source"]), "不许声称 git 提交"
        assert document["traceability"]["gitCommit"] is None
        assert document["traceability"]["gitClean"] is None

    @pytest.mark.skipif(not (ROOT / "build" / "harness-bundle" / "pet-harness.manifest.json").is_file(),
                        reason=REASON)
    def test_notices_name_every_crate_and_ship_license_texts(self):
        staging = self.STAGING
        manifest = json.loads((staging / helper.MANIFEST_NAME).read_text(encoding="utf-8"))
        third_party = [item for item in manifest["packages"] if item["origin"] == "third-party"]
        own = [item for item in manifest["packages"] if item["origin"] == "own"]
        assert third_party and own, "本仓库 crate 与第三方 crate 都要记进清单"
        notice = (staging / locate_mod.NOTICE_NAME).read_text(encoding="utf-8")
        for item in third_party:
            assert f"| {item['name']} | {item['version']} |" in notice, item
        for item in own:
            assert f"- {item['name']} {item['version']}" in notice, item
        texts = (staging / locate_mod.LICENSES_NAME).read_text(encoding="utf-8")
        assert "Permission is hereby granted, free of charge" in texts, "MIT 正文必须随包"
        assert "Apache License" in texts and "Version 2.0" in texts, "Apache-2.0 正文必须随包"
        assert "rusqlite" in notice and "public domain" in notice


# --------------------------------------------------------------------------- 四、动态导入清单


class TestDynamicImportListCoversTheHarnessLane:
    """R2 接线加了两个惰性模块；漏登记就会在冻结包里第一次开引擎时崩。"""

    def _variant_args(self, variant: str) -> list[str]:
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        result = subprocess.run(
            [sys.executable, str(DYNAMIC_HIDDEN), "--variant", variant],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
        )
        assert result.returncode == 0, result.stderr
        return [line for line in result.stdout.split() if line]

    def test_chat_variant_carries_the_harness_modules(self):
        assert "pet.assistant.harness_lane" in self._variant_args("webm-chat")
        assert "pet.assistant.harness_sessions" in self._variant_args("webm-chat")

    def test_no_chat_variant_does_not(self):
        """no-chat 变体整包排除 pet.assistant：再 hidden-import 与排除清单自相矛盾。"""
        assert "pet.assistant.harness_lane" not in self._variant_args("webm")

    def test_check_mode_passes(self):
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
        result = subprocess.run(
            [sys.executable, str(DYNAMIC_HIDDEN), "--check"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr


# --------------------------------------------------------------------------- 五、运行期校验


class TestLocateVerifiesThePackagedCopy:
    def _fake_bundle(self, tmp_path: Path, *, good: bool = True) -> Path:
        meipass = tmp_path / "_internal"
        bindir = meipass / locate_mod.PACKAGE_BIN_DIR
        bindir.mkdir(parents=True)
        binary = bindir / locate_mod.binary_name()
        binary.write_bytes(b"stub harness payload")
        binary.chmod(0o755)
        digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        (bindir / locate_mod.MANIFEST_NAME).write_text(json.dumps({
            "schemaVersion": 1,
            "version": "0.1.0",
            "target": "x86_64-windows",
            "sha256": digest if good else "1" * 64,
            "size": binary.stat().st_size,
        }), encoding="utf-8")
        return meipass

    def test_locate_finds_the_packaged_copy_first(self, tmp_path, monkeypatch):
        """**无 override 时**包优先于开发树；本机的 override 指向 debug，会盖住这一条。"""
        monkeypatch.delenv(locate_mod.ENV_BIN, raising=False)
        meipass = self._fake_bundle(tmp_path)
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        assert locate_mod.locate_pet_harness() == meipass / locate_mod.PACKAGE_BIN_DIR / locate_mod.binary_name()

    def test_a_valid_override_still_wins_over_the_packaged_copy(self, tmp_path, monkeypatch):
        """包优先不是「包永远赢」：显式 override 仍压过包，协议测试的 debug 二进制照旧被选中。"""
        meipass = self._fake_bundle(tmp_path)
        override = tmp_path / "dev-tree" / helper.BINARY_NAME
        override.parent.mkdir(parents=True)
        override.write_bytes(b"stub dev harness")
        override.chmod(0o755)
        monkeypatch.setenv(locate_mod.ENV_BIN, str(override))
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        assert locate_mod.locate_pet_harness() == override

    def test_a_broken_override_is_an_error_and_never_falls_back(self, tmp_path, monkeypatch):
        """override 指向缺失文件时点名报错，绝不悄悄回落到包里的那一份。"""
        meipass = self._fake_bundle(tmp_path)
        package = meipass / locate_mod.PACKAGE_BIN_DIR / helper.BINARY_NAME
        missing = tmp_path / "no-such-harness" / helper.BINARY_NAME
        assert not missing.is_file()
        monkeypatch.setenv(locate_mod.ENV_BIN, str(missing))
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        with pytest.raises(locate_mod.HarnessBinaryMissing) as error:
            locate_mod.locate_pet_harness()
        assert locate_mod.ENV_BIN in str(error.value)
        assert str(package) in error.value.searched, "报错要把还能去哪儿找写清楚"

        # 包里那一份是好好的：抛错不是「找不到」，而是 override 契约拒绝偷偷回落。
        monkeypatch.delenv(locate_mod.ENV_BIN, raising=False)
        assert locate_mod.locate_pet_harness() == package

    def test_verify_accepts_a_matching_copy(self, tmp_path, monkeypatch):
        meipass = self._fake_bundle(tmp_path)
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        manifest = locate_mod.verify_packaged_binary()
        assert manifest["version"] == "0.1.0"
        assert locate_mod.read_manifest()["sha256"] == manifest["sha256"]

    def test_verify_rejects_a_replaced_binary(self, tmp_path, monkeypatch):
        meipass = self._fake_bundle(tmp_path, good=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        with pytest.raises(locate_mod.HarnessBinaryMismatch) as error:
            locate_mod.verify_packaged_binary()
        assert "sha256" in str(error.value)

    def test_verify_rejects_a_copy_without_a_manifest(self, tmp_path, monkeypatch):
        meipass = tmp_path / "_internal"
        bindir = meipass / locate_mod.PACKAGE_BIN_DIR
        bindir.mkdir(parents=True)
        stub_binary = bindir / locate_mod.binary_name()
        stub_binary.write_bytes(b"stub")
        stub_binary.chmod(0o755)
        monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
        with pytest.raises(locate_mod.HarnessBinaryMismatch):
            locate_mod.verify_packaged_binary()

    def test_dev_tree_has_no_manifest(self, monkeypatch):
        """开发树里没有清单：``read_manifest()`` 返回 None，而不是抛错。"""
        monkeypatch.delenv("PET_HARNESS_BIN", raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(ROOT / "no-such-meipass"), raising=False)
        assert locate_mod.read_manifest() is None
