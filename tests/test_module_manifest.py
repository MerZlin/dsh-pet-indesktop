# -*- coding: utf-8 -*-
"""目录包自带模块声明（``<包>/module.toml``）的体检。

4.5.0 B-2「注册机制雏形」把内置模块的登记面从 ``pet/features.py`` 的静态清单
挪到了各功能包自己带的 ``module.toml``。本文件钉住四件事：

1. **schema**：缺字段 / 未知键 / 类型不对 / 版本不认识 / 畸形 TOML / id 与目录名
   不一致，全部在装载期报错（**不是**告警、更不是静默忽略）——拼错的
   ``requires`` 被忽略，表现是「模块点了没反应」，比启动失败难查得多；
2. **装载**：入口存在性（文件级检查，绝不 import）、多问题一次性报全、空目录
   回退（打包产物没带上声明时行为与今天完全一致）；
3. **与静态清单的过渡期一致性**：同 id 两处都写必须逐字段一致，合成表取声明
   建出来的那份对象（这条是**活性断言**：删掉声明层装载，它就红）；
4. **门控等价**：``is_active`` 走声明路径的结果与静态路径逐 id 相同——本轮不改
   任何门控语义。

另有两格守卫：三端构建脚本都得把每一份 ``module.toml`` 打进产物（onedir 把
``.py`` 打进 PYZ，磁盘上没有这些目录，漏了只会静默回退）；装载器必须零 Qt。
"""
from __future__ import annotations

import dataclasses
import subprocess
import sys
from pathlib import Path

import pytest

from pet import features, module_manifest
from pet.features import DECLARED_FEATURES, FEATURES, MANIFESTS, STATIC_FEATURES
from pet.module_manifest import ModuleManifestError

REPO = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = REPO / "pet"
BUILD_SCRIPTS = {
    "windows": REPO / "scripts" / "build_onedir.ps1",
    "linux": REPO / "scripts" / "build_linux.sh",
    "macos": REPO / "scripts" / "build_macos.sh",
}

#: 本轮迁移到声明层的模块（后续批次会继续搬，所以这里用「至少这些」而不是相等）。
MIGRATED = {"weather", "divination", "file_interpret"}

_MINIMAL = """schema_version = 1

[module]
id = "{feature_id}"
name = "示例"
desc = "一句话说明。"
category = "生活"
batch = 1
entry = "pet.{feature_id}"
"""


def _root(tmp_path: Path) -> Path:
    """造一个包根目录：名字必须是 ``pet``——``entry`` 的点号路径要求以它开头。"""
    root = tmp_path / "pet"
    root.mkdir(exist_ok=True)
    return root


def _write_package(
    tmp_path: Path, feature_id: str, body: str | None = None, *, entry: bool = True
) -> Path:
    """在包根下造一个功能包（目录名 = id），返回 module.toml 路径。"""
    package = _root(tmp_path) / feature_id
    package.mkdir(parents=True)
    if entry:
        (package / "__init__.py").write_text("", encoding="utf-8")
    path = package / module_manifest.MANIFEST_NAME
    path.write_text(body if body is not None else _MINIMAL.format(feature_id=feature_id),
                    encoding="utf-8")
    return path


def _problems(callable_, *args, **kwargs) -> str:
    """跑一个应当失败的装载动作，返回聚合后的错误文案。"""
    with pytest.raises(ModuleManifestError) as excinfo:
        callable_(*args, **kwargs)
    return "；".join(excinfo.value.problems)


def _with(body: str, line: str) -> str:
    """整行替换``body`` 里的同名键（TOML 不允许同一张表里重复定义键）。"""
    key = line.split("=", 1)[0].strip()
    kept = [old for old in body.splitlines() if old.split("=", 1)[0].strip() != key]
    return "\n".join([*kept, line]) + "\n"


# ==================================================== 一、schema（形状校验）
class TestSchema:
    def test_minimal_manifest_fills_defaults(self, tmp_path):
        path = _write_package(tmp_path, "demo")
        manifest = module_manifest.parse_manifest(path, expected_id="demo")
        assert manifest.id == "demo"
        assert manifest.entry == "pet.demo"
        assert manifest.batch == 1
        # 可选键有默认值：最小集（id/名字/依赖/入口/配置键）不需要写满 14 个字段
        assert manifest.requires == ()
        assert manifest.optional_deps == ()
        assert manifest.config_keys == ()
        assert manifest.entry_names == ()
        assert manifest.needs_network is False
        assert manifest.needs_external_process is False
        assert manifest.path == path

    def test_entry_names_are_user_facing_strings(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo") + (
            'config_keys = ["demo_enabled"]\n'
            'entry_names = ["「示例入口」"]\n'
            "needs_paid = true\n"
        )
        manifest = module_manifest.parse_manifest(_write_package(tmp_path, "demo", body))
        assert manifest.config_keys == ("demo_enabled",)
        assert manifest.entry_names == ("「示例入口」",)
        assert manifest.needs_paid is True

    def test_missing_required_key(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo").replace('desc = "一句话说明。"\n', "")
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "desc" in problems and "缺必填键" in problems

    def test_unknown_module_key_is_an_error(self, tmp_path):
        # 拼错的键（require 少个 s）如果被静默忽略，声明就"看起来写了、实际没生效"
        body = _MINIMAL.format(feature_id="demo") + 'require = ["chat"]\n'
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "require" in problems and "不认识的键" in problems

    def test_unknown_top_level_key_is_an_error(self, tmp_path):
        body = "schema_version = 1\nname = 3\n" + _MINIMAL.format(feature_id="demo").split("\n", 1)[1]
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "顶层不认识的键" in problems

    @pytest.mark.parametrize(
        "extra, expected",
        [
            ('batch = "1"\n', "batch"),
            ("needs_network = 1\n", "needs_network"),
            ('requires = "chat"\n', "requires"),
            ("config_keys = [1]\n", "config_keys"),
            ('menu_action_ids = [""]\n', "menu_action_ids"),
            ('entry_names = "入口"\n', "entry_names"),
        ],
    )
    def test_type_errors(self, tmp_path, extra, expected):
        body = _with(_MINIMAL.format(feature_id="demo"), extra.strip())
        problems = _problems(
            module_manifest.parse_manifest, _write_package(tmp_path, "demo", body)
        )
        assert expected in problems

    @pytest.mark.parametrize("version_line", ["", "schema_version = 2\n", 'schema_version = "1"\n'])
    def test_schema_version_must_be_known(self, tmp_path, version_line):
        body = version_line + _MINIMAL.format(feature_id="demo").split("\n", 1)[1]
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "schema_version" in problems

    def test_malformed_toml(self, tmp_path):
        problems = _problems(
            module_manifest.parse_manifest,
            _write_package(tmp_path, "demo", "schema_version = = 1\n"),
        )
        assert "不是合法 TOML" in problems

    def test_missing_module_table(self, tmp_path):
        problems = _problems(
            module_manifest.parse_manifest,
            _write_package(tmp_path, "demo", "schema_version = 1\n"),
        )
        assert "[module]" in problems

    def test_id_must_match_directory_name(self, tmp_path):
        # 从别的包复制过来忘了改 id：目录名与 id 漂移，"目录放进来就能跑"就成了猜谜
        problems = _problems(
            module_manifest.parse_manifest,
            _write_package(tmp_path, "demo"),
            expected_id="other",
        )
        assert "不一致" in problems

    def test_id_shape(self, tmp_path):
        body = _MINIMAL.format(feature_id="Demo-1")
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "Demo-1", body))
        assert "小写字母" in problems

    def test_desc_must_be_single_line(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo").replace('desc = "一句话说明。"', 'desc = "两行\\n文案"')
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "换行" in problems

    def test_entry_must_be_dotted(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo").replace('entry = "pet.demo"', 'entry = "demo"')
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "entry" in problems


# ==================================================== 二、装载（发现与入口）
class TestDiscover:
    def test_no_root_or_no_manifest_is_empty(self, tmp_path):
        assert module_manifest.discover(_root(tmp_path)) == ()
        assert module_manifest.discover(tmp_path / "missing") == ()

    def test_discovers_packages_in_directory_order(self, tmp_path):
        _write_package(tmp_path, "zulu")
        _write_package(tmp_path, "alpha")
        (_root(tmp_path) / "not_a_package").mkdir()
        assert [m.id for m in module_manifest.discover(_root(tmp_path))] == ["alpha", "zulu"]

    def test_missing_entry(self, tmp_path):
        _write_package(tmp_path, "demo", entry=False)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "entry" in problems and "找不到对应模块" in problems

    def test_entry_outside_package_root(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo").replace('entry = "pet.demo"', 'entry = "other.demo"')
        _write_package(tmp_path, "demo", body)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "不在" in problems

    def test_single_file_module_entry_is_accepted(self, tmp_path):
        # pet/vision.py 这类单文件模块没有自己的目录，入口判定要认 .py
        root = _root(tmp_path)
        (root / "solo").mkdir()
        (root / "solo.py").write_text("", encoding="utf-8")
        (root / "solo" / module_manifest.MANIFEST_NAME).write_text(
            _MINIMAL.format(feature_id="solo"), encoding="utf-8"
        )
        manifests = module_manifest.discover(root)
        assert [m.id for m in manifests] == ["solo"]

    def test_problems_from_several_packages_are_aggregated(self, tmp_path):
        _write_package(tmp_path, "broken_one", "schema_version = 1\n")
        _write_package(tmp_path, "broken_two", entry=False)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "broken_one" in problems and "broken_two" in problems


# ==================================================== 三、与静态清单过渡期共存
class TestStaticReconciliation:
    def test_migrated_modules_are_declared(self):
        assert MIGRATED <= set(DECLARED_FEATURES)

    def test_every_declared_spec_matches_the_static_entry(self):
        for feature_id, declared in DECLARED_FEATURES.items():
            static = STATIC_FEATURES[feature_id]
            assert module_manifest.spec_differences(static, declared) == (), feature_id

    def test_runtime_table_uses_the_declared_specs(self):
        # 活性断言：合成表里的对象就是声明建出来的那份。删掉声明层装载这条立刻红。
        for feature_id in DECLARED_FEATURES:
            assert FEATURES[feature_id] is DECLARED_FEATURES[feature_id], feature_id
            assert FEATURES[feature_id] is not STATIC_FEATURES[feature_id], feature_id
            assert FEATURES[feature_id] == STATIC_FEATURES[feature_id], feature_id

    def test_manifests_on_disk_match_the_loaded_and_merged_tables(self):
        assert len(MANIFESTS) == len(DECLARED_FEATURES)
        for manifest in MANIFESTS:
            assert manifest.path is not None and manifest.path.is_file()
            assert manifest.path.parent.name == manifest.id
            assert manifest.path.parent.parent == features.PACKAGE_ROOT

    def test_load_declared_reads_the_real_package_root(self):
        manifests, declared = features.load_declared(STATIC_FEATURES, features.PACKAGE_ROOT)
        assert manifests == MANIFESTS
        assert declared == DECLARED_FEATURES

    def test_merging_keeps_the_static_declaration_order(self):
        # 声明层覆盖不改变插入位置：功能页组内顺序与 MIGRATION_BASELINE 都靠它
        assert list(FEATURES) == list(STATIC_FEATURES)

    def test_static_entry_is_still_the_fallback(self):
        # 声明层缺席（打包产物没带 module.toml）时，行为必须与今天完全一致
        assert features.merge_declared(STATIC_FEATURES, {}) == STATIC_FEATURES


class TestMergeRules:
    def test_mismatch_between_declared_and_static_raises(self):
        declared = dict(DECLARED_FEATURES)
        declared["weather"] = dataclasses.replace(STATIC_FEATURES["weather"], name="天汽")
        problems = _problems(
            features.merge_declared, STATIC_FEATURES, declared, MANIFESTS
        )
        assert "weather" in problems and "name" in problems and "不一致" in problems

    def test_declared_only_module_is_appended(self):
        only = dataclasses.replace(STATIC_FEATURES["weather"], id="newcomer")
        merged = features.merge_declared(STATIC_FEATURES, {"newcomer": only})
        assert list(merged)[-1] == "newcomer"
        assert merged["newcomer"] is only

    def test_declared_only_module_joins_dependency_resolution(self, monkeypatch):
        only = dataclasses.replace(STATIC_FEATURES["file_interpret"], id="newcomer")
        merged = features.merge_declared(STATIC_FEATURES, {"newcomer": only})
        monkeypatch.setattr(features, "FEATURES", merged)
        assert features.resolve_dependencies(["newcomer"]).blocked == {"newcomer": ("chat",)}
        assert features.resolve_dependencies(["newcomer", "chat"]).active == frozenset(
            {"newcomer", "chat"}
        )


class TestLoadDeclaredSemantics:
    def test_unknown_dependency(self, tmp_path):
        _write_package(
            tmp_path, "demo", _MINIMAL.format(feature_id="demo") + 'requires = ["nope"]\n'
        )
        problems = _problems(features.load_declared, STATIC_FEATURES, _root(tmp_path))
        assert "依赖不存在的模块" in problems and "nope" in problems

    def test_self_dependency(self, tmp_path):
        _write_package(
            tmp_path, "demo", _MINIMAL.format(feature_id="demo") + 'optional_deps = ["demo"]\n'
        )
        problems = _problems(features.load_declared, STATIC_FEATURES, _root(tmp_path))
        assert "依赖了自己" in problems

    @pytest.mark.parametrize(
        "extra, expected",
        [('category = "不存在"\n', "未登记的分组"), ("batch = 9\n", "未知批次")],
    )
    def test_category_and_batch_must_be_registered(self, tmp_path, extra, expected):
        body = _with(_MINIMAL.format(feature_id="demo"), extra.strip())
        _write_package(tmp_path, "demo", body)
        problems = _problems(features.load_declared, STATIC_FEATURES, _root(tmp_path))
        assert expected in problems

    def test_declared_modules_may_depend_on_each_other(self, tmp_path):
        _write_package(tmp_path, "base")
        _write_package(
            tmp_path, "demo", _MINIMAL.format(feature_id="demo") + 'requires = ["base"]\n'
        )
        manifests, declared = features.load_declared(STATIC_FEATURES, _root(tmp_path))
        assert set(declared) == {"base", "demo"}
        assert declared["demo"].requires == ("base",)

    def test_declared_modules_may_depend_on_static_ones(self, tmp_path):
        _write_package(
            tmp_path, "demo", _MINIMAL.format(feature_id="demo") + 'requires = ["chat"]\n'
        )
        _, declared = features.load_declared(STATIC_FEATURES, _root(tmp_path))
        assert declared["demo"].requires == ("chat",)


# ==================================================== 四、门控等价
class TestGatingEquivalence:
    def _active_ids(self, enabled, expected):
        from pet import feature_activation

        feature_activation.freeze_snapshot_for_tests(enabled)
        try:
            got = {fid for fid in STATIC_FEATURES if feature_activation.is_active(fid)}
            assert got == set(expected)
        finally:
            feature_activation.reset_snapshot_for_tests()

    def test_declared_modules_are_gated_like_static_ones(self):
        # 声明路径不引入任何新的门控语义：结果必须与 resolve_dependencies 一致
        self._active_ids(["weather", "divination"], {"weather", "divination"})
        # file_interpret 硬依赖 chat：只勾它 → 不可用（与静态路径同一条规则）
        self._active_ids(["file_interpret"], set())
        self._active_ids(["file_interpret", "chat"], {"file_interpret", "chat"})

    def test_unknown_ids_stay_ungated(self):
        from pet import feature_activation

        feature_activation.freeze_snapshot_for_tests([])
        try:
            assert feature_activation.is_active("") is True
            assert feature_activation.is_active("not_a_module") is True
        finally:
            feature_activation.reset_snapshot_for_tests()


# ==================================================== 五、打包面与零 Qt
class TestPackaging:
    def test_every_manifest_is_bundled_by_all_three_builds(self):
        # 漏了 --add-data 不会报错：产物里扫不到声明，静默回退静态清单
        for name, script in BUILD_SCRIPTS.items():
            text = script.read_text(encoding="utf-8-sig")
            for manifest in MANIFESTS:
                package = manifest.id
                if name == "windows":
                    expected = f"pet\\{package}\\module.toml;pet\\{package}"
                else:
                    expected = f"pet/{package}/module.toml:pet/{package}"
                assert expected in text, f"{name} 构建脚本缺少 {expected}"


def test_loader_module_imports_no_qt():
    """装载器由 features.py 在启动早期 import：源码级 + 子进程双保险。"""
    source = (PACKAGE_ROOT / "module_manifest.py").read_text(encoding="utf-8")
    assert "PySide6" not in source
    code = (
        "import sys, pet.module_manifest;"
        "bad=[m for m in sys.modules if m.split('.')[0] in "
        "{'PySide6','PyQt5','PyQt6','shiboken6'}];"
        "print(','.join(bad))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ""
