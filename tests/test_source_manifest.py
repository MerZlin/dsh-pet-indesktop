# -*- coding: utf-8 -*-
"""源清单（`scripts/source_manifest.py`）——生成与校验的牙口测试（B2 改判面）。

为什么单独钉住：B2 判成「以源清单追溯」之后，「这个包出自哪份源码」就只由这份清单回答
（这棵树的 harness 工作树没有可用提交，也没有 ``git revert`` 这条路）。清单要是能收进
生成物、能把凭据读进哈希、能悄悄漏掉一个目录，或者能声称一个 commit，追溯就是假的——
而那种假在用户机器上完全看不出来。五类断言：

1. **只收源文件**：``target/``、``.git/``、缓存、运行历史、二进制资产不进清单；
2. **不读秘密**：凭据与用户配置在**打开之前**排除（连哈希都不出现）；
3. **不伪称 git**：清单没有 ``commit``/``clean``，校验器见到就打红；
4. **有牙**：树里改一个字节 / 多一个文件 / 清单被改一个字段都必须判红；
5. **接线**：三端构建脚本与 harness 打包脚本都真的生成并校验它。
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "source_manifest.py"
BUILD_PS1 = ROOT / "scripts" / "build_onedir.ps1"
BUILD_LINUX = ROOT / "scripts" / "build_linux.sh"
BUILD_MACOS = ROOT / "scripts" / "build_macos.sh"
BUNDLE_HELPER = ROOT / "scripts" / "build_harness_bundle.py"

from pet.harness_client import locate as locate_mod  # noqa: E402  —— 落点契约的唯一真相源
from scripts import source_manifest as sm  # noqa: E402  —— 被测模块


def _run(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, cwd=str(cwd or ROOT), check=False,
    )


def _tree(root: Path) -> Path:
    """一棵小源码树：源文件 + 生成物 + 运行历史 + 二进制资产各就各位。"""
    for rel, text in {
        "Cargo.lock": "version = 4\n",
        "Cargo.toml": "[package]\n",
        "src/main.rs": "fn main() {}\n",
        "src/nested/mod.rs": "pub fn f() {}\n",
        "docs/README.md": "# hi\n",
        "tools/tool.py": "print(1)\n",
        # 生成物 / 版本控制 / 缓存 / 运行历史：一条都不许进清单
        "target/debug/generated.rs": "compiled\n",
        "dist-petcore/check.json": "{}\n",
        "dist-petcore/.work/assets-copy/manifest.json": "{}\n",
        ".git/HEAD": "ref: refs/heads/main\n",
        "runs/session.jsonl": '{"event":"hi"}\n',
        ".scratch/notes.md": "scratch\n",
        "__pycache__/tool.pyc": "binary\n",
        "state/store.sqlite3": "db\n",
        "state/hold.lease": "lease\n",
        "state/run.log": "log\n",
        "assets/hero.webp": "webp\n",
    }.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def _frozen(path: Path, groups: dict) -> Path:
    """冻结的清单：按给定 sha 组装，``treeSha256`` 用模块口径算（用于改一个字段的负例）。"""
    files = [{"path": rel, "sha256": digest} for rel, digest in sorted(groups.items())]
    document = {
        "schemaVersion": sm.SCHEMA_VERSION,
        "name": "probe",
        "traceability": {"basis": "source-manifest", "gitCommit": None, "gitClean": None,
                         "statement": "以源清单追溯"},
        "toolchain": {"python": {"implementation": "CPython", "version": "3.13.0"}},
        "lockfiles": {},
        "treeSha256": sm.tree_digest(files),
        "fileCount": len(files),
        "files": files,
    }
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- 一、只收源文件


class TestOnlySourceFiles:
    def test_generated_history_and_binary_assets_stay_out(self, tmp_path):
        document = sm.build_manifest(_tree(tmp_path / "tree"), name="probe")
        assert [item["path"] for item in document["files"]] == [
            "Cargo.lock", "Cargo.toml", "docs/README.md", "src/main.rs", "src/nested/mod.rs",
            "tools/tool.py",
        ], document["files"]

    def test_paths_are_relative_posix_and_sorted(self, tmp_path):
        document = sm.build_manifest(_tree(tmp_path / "tree"))
        paths = [item["path"] for item in document["files"]]
        assert paths == sorted(paths), "顺序是摘要口径的一半，必须稳定"
        assert not [path for path in paths if path.startswith(("/", "\\")) or "\\" in path]

    def test_the_manifest_does_not_list_itself(self, tmp_path):
        """`--out` 落在树内时不能把自己写进清单：否则第二次校验立刻红。"""
        tree = _tree(tmp_path / "tree")
        out = tree / "probe.source-manifest.json"
        first = sm.write_manifest(tree, out, name="probe")
        assert "probe.source-manifest.json" not in [item["path"] for item in first["files"]]
        again = sm.write_manifest(tree, out, name="probe")
        assert again["treeSha256"] == first["treeSha256"]

    def test_two_runs_produce_identical_bytes(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        sm.write_manifest(tree, tmp_path / "a.json", name="probe")
        sm.write_manifest(tree, tmp_path / "b.json", name="probe")
        assert (tmp_path / "a.json").read_bytes() == (tmp_path / "b.json").read_bytes()

    def test_a_run_history_extension_is_not_source(self, tmp_path):
        tree = tmp_path / "tree"
        tree.mkdir()
        (tree / "keep.py").write_text("x", encoding="utf-8")
        for name in ("store.sqlite3", "store.sqlite3-wal", "hold.lease", "run.log", "a.pyc"):
            (tree / name).write_text("x", encoding="utf-8")
        document = sm.build_manifest(tree)
        assert [item["path"] for item in document["files"]] == ["keep.py"]

    def test_the_per_variant_build_marker_is_not_source(self, tmp_path):
        """`packaging/build_variant.py` 是每次构建按变体重写的标记，不是源码。

        留在清单里，四份产物必然有三份与源码树差这一处——那份差不是漂移，是把"这次
        构建选了哪个变体"的产物当成了源码，于是看清单的人要重新解释一遍。同名文件在
        别处仍然是源码：按相对路径排除，不是按文件名。
        """
        tree = tmp_path / "tree"
        (tree / "packaging").mkdir(parents=True)
        (tree / "elsewhere").mkdir()
        (tree / "packaging" / "build_variant.py").write_text("VARIANT = 'webm'\n", encoding="utf-8")
        (tree / "elsewhere" / "build_variant.py").write_text("x = 1\n", encoding="utf-8")
        document = sm.build_manifest(tree)
        assert [item["path"] for item in document["files"]] == ["elsewhere/build_variant.py"]


CARGO_CACHEDIR_TAG = (
    f"{sm.CARGO_CACHEDIR_TAG_SIGNATURE}\n"
    "# This file is a cache directory tag created by cargo.\n"
    "# For information about cache directory tags see https://bford.info/cachedir/\n"
)


def _cargo_target(root: Path, name: str = "target-memfix",
                  *, markers: tuple[str, ...] = (".rustc_info.json", "CACHEDIR.TAG")) -> Path:
    """一棵 Cargo 构建缓存目录（自定义 CARGO_TARGET_DIR 时目录名不一定是 ``target``）。"""
    target = root / name
    content = {
        "CACHEDIR.TAG": CARGO_CACHEDIR_TAG,
        ".rustc_info.json": '{"rustc_fingerprint":1}\n',
        "debug/.cargo-lock": "lock\n",
        "debug/.cargo-build-lock": "lock\n",
        "debug/.cargo-artifact-lock": "lock\n",
        "debug/deps/pet_harness-abc.d": "crates/pet-harness/src/lib.rs:\n",
        "debug/deps/libpet_harness-abc.rmeta": "metadata\n",
        "debug/.fingerprint/pet-harness-abc/lib-pet_harness.json": "{}\n",
    }
    for rel, text in content.items():
        if rel in (".rustc_info.json", "CACHEDIR.TAG") and rel not in markers:
            continue
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return target


class TestCargoTargetDirectories:
    """Cargo 构建输出目录（含自定义 CARGO_TARGET_DIR）不是源码。"""

    def test_a_custom_cargo_target_directory_is_not_source(self, tmp_path):
        """`target-memfix` 的 CACHEDIR.TAG / .rustc_info.json / 锁文件与依赖产物都不进清单。

        目录名不再固定为 ``target``：四份发布清单混进 2,236 条来自本机
        ``target-memfix/`` 的缓存条目，换台机器重算清单就报缺项。
        """
        tree = _tree(tmp_path / "tree")
        _cargo_target(tree, "target-memfix")
        document = sm.build_manifest(tree)
        assert [item["path"] for item in document["files"]] == [
            "Cargo.lock", "Cargo.toml", "docs/README.md", "src/main.rs", "src/nested/mod.rs",
            "tools/tool.py",
        ], document["files"]

    @pytest.mark.parametrize("name", ["target-memfix", "target-debug", "cargo-out", "build-out"])
    def test_any_custom_cargo_target_directory_name_is_recognised_by_markers(self, tmp_path, name):
        tree = _tree(tmp_path / "tree")
        _cargo_target(tree, name)
        document = sm.build_manifest(tree)
        paths = [item["path"] for item in document["files"]]
        assert not [path for path in paths if path.startswith(f"{name}/")], paths
        assert "src/main.rs" in paths and "Cargo.toml" in paths

    @pytest.mark.parametrize("markers", [
        (".rustc_info.json",),
        ("CACHEDIR.TAG",),
        (),
    ])
    def test_cargo_target_detection_uses_cargo_markers_not_only_its_root_files(self, tmp_path, markers):
        """只有一种根部标记（或只剩 profile 目录的 Cargo 锁）时仍按构建目录语义排除。"""
        tree = _tree(tmp_path / "tree")
        _cargo_target(tree, "target-partial", markers=markers)
        paths = [item["path"] for item in sm.build_manifest(tree)["files"]]
        assert not [path for path in paths if path.startswith("target-partial/")], paths

    def test_custom_cargo_cache_changes_do_not_change_the_tree_digest(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        target = _cargo_target(tree, "target-memfix")
        before = sm.build_manifest(tree)
        (target / ".rustc_info.json").write_text('{"rustc_fingerprint":2}\n', encoding="utf-8")
        (target / "CACHEDIR.TAG").write_text(CARGO_CACHEDIR_TAG + "# refreshed\n", encoding="utf-8")
        (target / "debug" / ".cargo-lock").write_text("lock changed\n", encoding="utf-8")
        (target / "debug" / "deps" / "fresh-123.d").write_text("changed\n", encoding="utf-8")
        after = sm.build_manifest(tree)
        assert after["files"] == before["files"]
        assert after["treeSha256"] == before["treeSha256"]

        (tree / "src" / "new.rs").write_text("pub fn added() {}\n", encoding="utf-8")
        changed = sm.build_manifest(tree)
        assert changed["treeSha256"] != before["treeSha256"]
        assert "src/new.rs" in [item["path"] for item in changed["files"]]

    @pytest.mark.parametrize("name", [
        "target-src", "target-notes", "targets", "targeting", "src/target_parser",
    ])
    def test_real_source_directories_with_target_like_names_are_kept(self, tmp_path, name):
        """按 Cargo 标记判定，不按 target 前缀误伤真实源码目录。"""
        tree = tmp_path / "tree"
        (tree / name).mkdir(parents=True)
        (tree / name / "keep.rs").write_text("pub fn keep() {}\n", encoding="utf-8")
        paths = [item["path"] for item in sm.build_manifest(tree)["files"]]
        assert f"{name}/keep.rs" in paths, paths

    def test_a_non_cargo_cachedir_tag_is_not_a_cargo_marker(self, tmp_path):
        tree = tmp_path / "tree"
        (tree / "target-notes").mkdir(parents=True)
        (tree / "target-notes" / "CACHEDIR.TAG").write_text("not a cargo marker\n", encoding="utf-8")
        (tree / "target-notes" / "notes.rs").write_text("fn n() {}\n", encoding="utf-8")
        paths = [item["path"] for item in sm.build_manifest(tree)["files"]]
        assert "target-notes/notes.rs" in paths, paths
        assert "target-notes/CACHEDIR.TAG" in paths, paths


# --------------------------------------------------------------------------- 二、不读秘密


class TestSecretFilesAreNeverOpened:
    SECRETS = (
        ".env", ".env.local", "id_rsa", "id_ed25519", "server.pem", "client.key",
        "store.pfx", "cookies.txt", "credentials.json", "auth.json", "token.json",
        "secrets.json", "config.json", "config-slot-0.json", "overlay-active-pets.json",
        ".ssh/config", ".ssh/id_rsa", ".aws/credentials",
    )

    def _secret_tree(self, root: Path) -> list[Path]:
        root.mkdir(parents=True, exist_ok=True)
        (root / "keep.py").write_text("x", encoding="utf-8")
        written = []
        for rel in self.SECRETS:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("SECRET-MARKER", encoding="utf-8")
            written.append(path)
        return written

    def test_no_secret_is_hashed_or_listed(self, tmp_path, monkeypatch):
        tree = tmp_path / "tree"
        secrets = self._secret_tree(tree)
        opened: list[str] = []
        original = sm.sha256_file

        def recorder(path):
            opened.append(Path(path).as_posix())
            return original(path)

        monkeypatch.setattr(sm, "sha256_file", recorder)
        document = sm.build_manifest(tree)

        assert [item["path"] for item in document["files"]] == ["keep.py"]
        # 「不读取」是可证的：被哈希过的文件里一个秘密都没有。
        for path in secrets:
            assert path.as_posix() not in opened, f"{path} 被读了"
        text = json.dumps(document, ensure_ascii=False)
        assert "SECRET-MARKER" not in text
        for name in (".env", "id_rsa", "server.pem", "credentials.json"):
            assert name not in [item["path"] for item in document["files"]]


# --------------------------------------------------------------------------- 三、不伪称 git


class TestNoGitClaim:
    def test_a_fresh_manifest_claims_no_commit_and_no_clean_tree(self, tmp_path):
        document = sm.build_manifest(_tree(tmp_path / "tree"), name="probe")
        assert "commit" not in document and "clean" not in document
        assert document["traceability"]["basis"] == "source-manifest"
        assert document["traceability"]["gitCommit"] is None
        assert document["traceability"]["gitClean"] is None
        assert "不声称" in document["traceability"]["statement"]

    @pytest.mark.parametrize("patch", [
        {"commit": "f999d77a"},
        {"clean": True},
        {"gitCommit": "f999d77a"},
        {"gitHead": "f999d77a"},
    ])
    def test_a_manifest_that_claims_git_fails_to_verify(self, tmp_path, patch):
        path = _frozen(tmp_path / "m.json", {"a.py": "a" * 64})
        document = json.loads(path.read_text(encoding="utf-8"))
        document.update(patch)
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(path)
        assert "声称" in str(error.value)

    def test_traceability_fields_must_stay_null(self, tmp_path):
        path = _frozen(tmp_path / "m.json", {"a.py": "a" * 64})
        document = json.loads(path.read_text(encoding="utf-8"))
        document["traceability"]["gitCommit"] = "f999d77a"
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(path)
        assert "gitCommit" in str(error.value)

    def test_the_basis_is_the_only_accepted_traceability(self, tmp_path):
        path = _frozen(tmp_path / "m.json", {"a.py": "a" * 64})
        document = json.loads(path.read_text(encoding="utf-8"))
        document["traceability"]["basis"] = "git"
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(path)
        assert "source-manifest" in str(error.value)


# --------------------------------------------------------------------------- 四、有牙


class TestVerifierHasTeeth:
    def _written(self, tmp_path: Path) -> tuple[Path, Path]:
        tree = _tree(tmp_path / "tree")
        manifest = tmp_path / "probe.source-manifest.json"
        sm.write_manifest(tree, manifest, name="probe")
        return tree, manifest

    def test_a_matching_tree_verifies(self, tmp_path):
        tree, manifest = self._written(tmp_path)
        assert sm.verify_manifest(manifest, root=tree)["fileCount"] == 6

    def test_self_consistency_alone_rejects_a_forged_tree_digest(self, tmp_path):
        """不给源码树也要判：树摘要由清单自己的 files 重算，改它就自相矛盾。"""
        _tree_, manifest = self._written(tmp_path)
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document["treeSha256"] = "0" * 64
        manifest.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(manifest)
        assert "treeSha256" in str(error.value)

    def test_one_changed_byte_is_reported(self, tmp_path):
        tree, manifest = self._written(tmp_path)
        (tree / "src" / "main.rs").write_text("fn main() { /* changed */ }\n", encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(manifest, root=tree)
        assert "内容变了" in str(error.value) and "src/main.rs" in str(error.value)

    def test_added_and_removed_files_are_reported(self, tmp_path):
        tree, manifest = self._written(tmp_path)
        (tree / "src" / "extra.rs").write_text("x", encoding="utf-8")
        (tree / "docs" / "README.md").unlink()
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(manifest, root=tree)
        message = str(error.value)
        assert "树里有、清单没有" in message and "src/extra.rs" in message
        assert "清单有、树里没有" in message and "docs/README.md" in message

    @pytest.mark.parametrize("field,value", [
        ("fileCount", 99),
        ("schemaVersion", 2),
        ("name", ""),
    ])
    def test_shape_violations_are_rejected(self, tmp_path, field, value):
        path = _frozen(tmp_path / "m.json", {"a.py": "a" * 64})
        document = json.loads(path.read_text(encoding="utf-8"))
        document[field] = value
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError):
            sm.verify_manifest(path)

    def test_a_tampered_file_digest_is_rejected(self, tmp_path):
        path = _frozen(tmp_path / "m.json", {"a.py": "a" * 64})
        document = json.loads(path.read_text(encoding="utf-8"))
        document["files"][0]["sha256"] = "b" * 64
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(path)
        assert "treeSha256" in str(error.value)

    @pytest.mark.parametrize("path_value", ["../escape.py", "/abs.py", "C:/abs.py", "a\\b.py"])
    def test_unsafe_paths_are_rejected(self, tmp_path, path_value):
        path = _frozen(tmp_path / "m.json", {path_value: "a" * 64})
        with pytest.raises(sm.SourceManifestError):
            sm.verify_manifest(path)

    def test_unsorted_or_duplicate_paths_are_rejected(self, tmp_path):
        document = {
            "schemaVersion": sm.SCHEMA_VERSION, "name": "probe",
            "traceability": {"basis": "source-manifest", "gitCommit": None, "gitClean": None},
            "toolchain": {"python": {"version": "3.13.0"}}, "lockfiles": {},
            "treeSha256": "0" * 64, "fileCount": 2,
            "files": [{"path": "b.py", "sha256": "a" * 64},
                      {"path": "a.py", "sha256": "a" * 64}],
        }
        path = tmp_path / "m.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        with pytest.raises(sm.SourceManifestError) as error:
            sm.verify_manifest(path)
        assert "升序" in str(error.value)

    def test_cli_exit_codes_are_machine_checkable(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        manifest = tmp_path / "m.json"
        write = _run("write", "--root", str(tree), "--out", str(manifest),
                     "--name", "probe", "--verify")
        assert write.returncode == 0, write.stderr
        assert _run("verify", "--manifest", str(manifest)).returncode == 0
        assert _run("verify", "--manifest", str(manifest), "--root", str(tree)).returncode == 0

        (tree / "src" / "main.rs").write_text("changed", encoding="utf-8")
        broken = _run("verify", "--manifest", str(manifest), "--root", str(tree))
        assert broken.returncode == 3, broken.stdout
        assert "内容变了" in broken.stderr
        assert _run("verify", "--manifest", str(tmp_path / "missing.json")).returncode == 3

    def test_write_with_verify_reports_drift_caused_by_a_tampered_output(self, tmp_path, monkeypatch):
        """`--verify` 不是仪式：落盘后被人改过就必须红（重读的是磁盘上那一份）。"""
        tree = _tree(tmp_path / "tree")
        out = tmp_path / "m.json"
        original = sm.load_manifest

        def tampering(path):
            document = original(path)
            document["treeSha256"] = "1" * 64
            return document

        monkeypatch.setattr(sm, "load_manifest", tampering)
        with pytest.raises(sm.SourceManifestError) as error:
            sm.write_manifest(tree, out, name="probe", verify=True)
        assert "落盘校验失败" in str(error.value)


# --------------------------------------------------------------------------- 五、锁文件与工具链


class TestLockfileAndToolchain:
    def test_the_root_cargo_lock_is_recorded_with_its_digest(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        document = sm.build_manifest(tree)
        expected = hashlib.sha256((tree / "Cargo.lock").read_bytes()).hexdigest()
        assert document["lockfiles"] == {"Cargo.lock": expected}
        assert expected in [item["sha256"] for item in document["files"]]

    def test_a_nested_fixture_lock_does_not_impersonate_the_build_lock(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        nested = tree / "eval" / "fixtures" / "ws" / "Cargo.lock"
        nested.parent.mkdir(parents=True)
        nested.write_text("fixture\n", encoding="utf-8")
        document = sm.build_manifest(tree)
        assert list(document["lockfiles"]) == ["Cargo.lock"]
        assert "eval/fixtures/ws/Cargo.lock" in [item["path"] for item in document["files"]]

    def test_a_tree_without_a_cargo_lock_records_nothing(self, tmp_path):
        tree = tmp_path / "pet"
        tree.mkdir()
        (tree / "a.py").write_text("x", encoding="utf-8")
        assert sm.build_manifest(tree)["lockfiles"] == {}

    def test_python_version_is_always_recorded(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        python = sm.build_manifest(tree)["toolchain"]["python"]
        assert python["version"] == platform.python_version()
        assert python["implementation"] == platform.python_implementation()

    def test_a_rust_pin_is_recorded_and_its_absence_is_not_invented(self, tmp_path):
        tree = _tree(tmp_path / "tree")
        assert "rust" not in sm.build_manifest(tree)["toolchain"]
        (tree / "rust-toolchain.toml").write_text(
            '[toolchain]\nchannel = "stable"\ncomponents = ["rustfmt"]\nprofile = "minimal"\n',
            encoding="utf-8",
        )
        rust = sm.build_manifest(tree)["toolchain"]["rust"]
        assert rust["channel"] == "stable"
        assert rust["pinnedBy"] == "rust-toolchain.toml"
        assert rust["components"] == ["rustfmt"]


# --------------------------------------------------------------------------- 六、接线


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def load_bundle_helper():
    spec = importlib.util.spec_from_file_location("build_harness_bundle", BUNDLE_HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestHarnessBundleWiring:
    def test_the_landing_name_comes_from_locate(self):
        helper = load_bundle_helper()
        assert helper.SOURCE_MANIFEST_NAME == locate_mod.SOURCE_MANIFEST_NAME
        assert locate_mod.SOURCE_MANIFEST_NAME == "pet-harness.source-manifest.json"

    def test_source_facts_points_at_the_manifest_instead_of_copying_it(self, tmp_path):
        """一处真相：版本清单只指源清单，不再抄 Cargo.lock/rustc，也绝不写提交。"""
        helper = load_bundle_helper()
        document = {"schemaVersion": 1, "treeSha256": "a" * 64, "fileCount": 3,
                    "lockfiles": {"Cargo.lock": "b" * 64}}
        facts = helper.source_facts(tmp_path, document)
        assert set(facts) == {"root", "sourceManifest"}
        assert facts["sourceManifest"]["path"] == f"bin/{locate_mod.SOURCE_MANIFEST_NAME}"
        assert facts["sourceManifest"]["treeSha256"] == "a" * 64
        assert "commit" not in json.dumps(facts)
        assert "cargoLockSha256" not in json.dumps(facts)

    def test_stage_writes_and_verifies_the_source_manifest(self):
        text = _text(BUNDLE_HELPER)
        assert "source_manifest.write_manifest(" in text
        assert "verify=True" in text
        stage = text.index("source_document = write_source_manifest(")
        assert stage < text.index('(staging / MANIFEST_NAME).write_text')

    def test_the_artifact_gate_rejects_a_bundle_without_a_source_manifest(self, tmp_path):
        helper = load_bundle_helper()
        manifest = {"schemaVersion": 1, "source": {"sourceManifest": {
            "path": f"bin/{locate_mod.SOURCE_MANIFEST_NAME}", "treeSha256": "a" * 64}}}
        with pytest.raises(helper.GateFailure) as error:
            helper.verify_packaged_source_manifest(tmp_path, manifest)
        assert "源清单" in str(error.value)

    def test_the_artifact_gate_rejects_two_manifests_from_different_trees(self, tmp_path):
        helper = load_bundle_helper()
        tree = _tree(tmp_path / "tree")
        document = sm.write_manifest(tree, tmp_path / "pet-harness.source-manifest.json",
                                     name="pet-harness")
        manifest = {"schemaVersion": 1, "source": {"sourceManifest": {
            "path": f"bin/{locate_mod.SOURCE_MANIFEST_NAME}", "treeSha256": "f" * 64}}}
        with pytest.raises(helper.GateFailure) as error:
            helper.verify_packaged_source_manifest(tmp_path, manifest)
        assert "不一致" in str(error.value)

        manifest["source"]["sourceManifest"]["treeSha256"] = document["treeSha256"]
        assert helper.verify_packaged_source_manifest(tmp_path, manifest)["fileCount"] == 6

    def test_the_staging_dir_must_carry_all_five_files(self, tmp_path):
        helper = load_bundle_helper()
        staging = tmp_path / "staging"
        staging.mkdir()
        (staging / helper.BINARY_NAME).write_bytes(b"binary")
        (staging / helper.MANIFEST_NAME).write_text("{}", encoding="utf-8")
        (staging / helper.NOTICE_NAME).write_text("n" * 400, encoding="utf-8")
        (staging / helper.LICENSES_NAME).write_text("l" * 400, encoding="utf-8")
        app = tmp_path / "app"
        (app / "_internal").mkdir(parents=True)
        with pytest.raises(helper.GateFailure) as error:
            helper.place(app, staging)
        assert helper.SOURCE_MANIFEST_NAME in str(error.value)


class TestPlatformBuildWiring:
    def test_windows_writes_the_product_manifest_after_pyinstaller(self):
        text = _text(BUILD_PS1)
        assert "scripts\\source_manifest.py write" in text
        assert "--name dsh-pet" in text and "--verify" in text
        write = text.index("scripts\\source_manifest.py write")
        assert write > text.index("python -m PyInstaller")
        assert write < text.index("[smoke] Launching")
        assert "_internal\\dsh-pet.source-manifest.json" in text

    @pytest.mark.parametrize("script,landing", [
        (BUILD_LINUX, "_internal/dsh-pet.source-manifest.json"),
        (BUILD_MACOS, "Contents/Frameworks/dsh-pet.source-manifest.json"),
    ])
    def test_posix_scripts_write_the_product_manifest_before_signing(self, script, landing):
        text = _text(script)
        assert "scripts/source_manifest.py write" in text
        assert "--name dsh-pet" in text and "--verify" in text
        assert landing in text
        assert text.index("scripts/source_manifest.py write") > text.index("-m PyInstaller")
        if script == BUILD_MACOS:  # 签名之后再改 .app 内容会让签名失效
            assert text.index("scripts/source_manifest.py write") < text.index("codesign --force")

    def test_the_product_manifest_write_failure_aborts_the_build(self):
        text = _text(BUILD_PS1)
        write = text.index("scripts\\source_manifest.py write")
        block = text[write:text.index("Write-Host", write)]
        assert "$LASTEXITCODE" in block and "throw" in block
