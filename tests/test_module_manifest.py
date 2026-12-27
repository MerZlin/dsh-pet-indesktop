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
打包面的守卫一共四条。三端构建脚本都得把每一份 ``module.toml`` 打进产物
（onedir 把 ``.py`` 打进 PYZ，磁盘上没有这些目录，漏了只会静默回退）；反过来，
**chat 的声明只许挂在 chat 变体分支上**——no-chat 变体 ``--exclude-module
pet.chat`` 之后，``--add-data`` 建出来的 ``pet/chat/`` 目录里只剩一份 module.toml，
那是 PEP 420 命名空间包而不是模块，装载期会把它判成「入口不在模块表里」的坏声明，
主进程与 ``--settings`` 都起不来（2026-10-24 的构建阻断）。同一根因的另一面是
``pet/__main__._chat_available``：判「这个变体有没有 chat」必须看**真实模块**
（spec 带 origin），不能看「``find_spec`` 不是 None」——命名空间 spec 会骗过它，
让设置进程带着 ``include_ai=True`` 去构造一个不存在的模块。最后两条守在装载面上：
no-chat 变体那 15 份声明能正常装载，而「声明在、模块不在」照旧必须抛错（修的是
构建输入，不是让装载器宽恕坏声明）。装载器必须零 Qt 那条另算。
"""
from __future__ import annotations

import dataclasses
import importlib.util
import re
import shutil
import subprocess
import sys
import types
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
#: 三端 ``--add-data`` 的唯一实现（名册来自 ``module_manifest.discover``）。
PACKAGING_DATAS = REPO / "scripts" / "packaging_datas.py"

#: 声明目录里**没有** ``__init__.py`` 的模块：它们的实现没有以 id 命名的包
#: （单文件的 ``pet/vision.py``，或散在别的包里的 island/context_menus/… 等）。
#: 这些目录只放 module.toml，靠 ``entry`` 指向真正的实现模块。
#: **这是一份基线名册**：``test_the_declaration_only_roster_matches_the_disk`` 拿磁盘
#: 逐目录对账，名册外新出现的只声明目录、名册内长出 ``__init__.py`` 的目录都红。
DECLARATION_ONLY = {
    "dynamic_island",
    "quick_launch",
    "stream_capture",
    "cross_screen",
    "system_tools",
    "vision",
}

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
        assert manifest.legacy_config_keys == ()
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

    def test_legacy_config_keys_are_a_separate_bucket(self, tmp_path):
        """配置兼容键与活配置键分两个桶：零读点的键不许冒充模块的配置面（审计 F14）。"""
        body = _MINIMAL.format(feature_id="demo") + (
            'config_keys = ["demo_enabled"]\n'
            'legacy_config_keys = ["demo_legacy_switch"]\n'
        )
        manifest = module_manifest.parse_manifest(_write_package(tmp_path, "demo", body))
        assert manifest.config_keys == ("demo_enabled",)
        assert manifest.legacy_config_keys == ("demo_legacy_switch",)
        # 不写这个键的老声明照读（schema 仍认 1：字段是可加的，不是新版本）；
        # 空默认值由 test_minimal_manifest_fills_defaults 钉着。

    def test_legacy_config_keys_reach_the_feature_spec(self, tmp_path):
        """声明字段必须一路传到 :class:`pet.features.FeatureSpec`，不许在半路丢掉。"""
        body = _MINIMAL.format(feature_id="demo") + 'legacy_config_keys = ["demo_legacy_switch"]\n'
        manifest = module_manifest.parse_manifest(_write_package(tmp_path, "demo", body))
        spec = module_manifest.spec_from_manifest(manifest)
        assert spec.legacy_config_keys == ("demo_legacy_switch",)
        assert spec.config_keys == ()

    def test_bundled_data_accepts_a_repo_relative_posix_root(self, tmp_path):
        """包目录之外的随包数据根：仓根相对 + POSIX 分隔符（三端共用同一条声明）。"""
        body = _MINIMAL.format(feature_id="demo") + 'bundled_data = ["assets/skills"]\n'
        manifest = module_manifest.parse_manifest(_write_package(tmp_path, "demo", body))
        assert manifest.bundled_data == ("assets/skills",)

    def test_bundled_data_paths_must_be_repo_relative_posix(self, tmp_path):
        """反斜杠 / 绝对路径 / ``..`` 都在装载期拒掉（存在性不在这里查，见模块头）。"""
        body = _MINIMAL.format(feature_id="demo")
        path = _write_package(tmp_path, "demo", body)
        for literal, marker in (
            ('"assets\\\\skills"', "反斜杠"),
            ('"D:/x"', "绝对路径"),
            ('"../outside"', "'..'"),
        ):
            path.write_text(body + f"bundled_data = [{literal}]\n", encoding="utf-8")
            problems = _problems(module_manifest.parse_manifest, path, expected_id="demo")
            assert "bundled_data" in problems and marker in problems, (literal, problems)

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
            ('legacy_config_keys = "x"\n', "legacy_config_keys"),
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

    @pytest.mark.parametrize("feature_id", ["1demo", "_demo"])
    def test_id_must_start_with_a_letter(self, tmp_path, feature_id):
        # schema 写的是「以字母开头」：数字/下划线开头能过 TOML、能当目录名，
        # 但不是合法标识符前缀，下游拼配置键/日志键会出事
        problems = _problems(
            module_manifest.parse_manifest,
            _write_package(tmp_path, feature_id, _MINIMAL.format(feature_id=feature_id)),
            expected_id=feature_id,
        )
        assert "必须以字母开头" in problems

    @pytest.mark.parametrize(
        "entry",
        [
            'pet.D:/dsh-pet-wt-b2/pet/weather',  # 绝对路径形态
            "pet.weather/x",  # 带路径分隔符
            "pet.weather.",  # 末尾空段
        ],
    )
    def test_entry_must_be_dotted_module_path(self, tmp_path, entry):
        body = _with(_MINIMAL.format(feature_id="demo"), f'entry = "{entry}"')
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "entry" in problems and "点号模块路径" in problems

    def test_desc_must_be_single_line(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo").replace('desc = "一句话说明。"', 'desc = "两行\\n文案"')
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "换行" in problems

    def test_entry_must_be_dotted(self, tmp_path):
        body = _MINIMAL.format(feature_id="demo").replace('entry = "pet.demo"', 'entry = "demo"')
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "entry" in problems

    @pytest.mark.parametrize("entry", ["pet.weather.child", "pet.a.b.c", "pet.weather.inner.child"])
    def test_multi_level_entry_is_rejected(self, tmp_path, entry):
        """入口只许包根的直接子模块：多级路径的存在性检查会执行父包。

        ``importlib.util.find_spec("pet.weather.child")`` 发现父包不在
        ``sys.modules`` 时先 ``__import__("pet.weather")``——父包的 ``__init__``
        就跑了。真实 PyInstaller 产物里已复现（父包哨兵抛错）。所以 schema 层
        直接限死两段，不靠逐级查找绕副作用。
        """
        body = _with(_MINIMAL.format(feature_id="demo"), f'entry = "{entry}"')
        problems = _problems(module_manifest.parse_manifest, _write_package(tmp_path, "demo", body))
        assert "直接子模块" in problems and "恰好两段" in problems
        assert entry in problems

    def test_manifest_size_is_capped(self, tmp_path):
        # 声明只放 id/文案/依赖/键名；几 MB 的文件不该在启动早期被整个读进来解析
        body = _MINIMAL.format(feature_id="demo") + "\n#" + "x" * module_manifest.MAX_MANIFEST_BYTES
        path = _write_package(tmp_path, "demo", body)
        assert path.stat().st_size > module_manifest.MAX_MANIFEST_BYTES
        problems = _problems(module_manifest.parse_manifest, path)
        assert "上限" in problems

    def test_deeply_nested_toml_is_a_manifest_error(self, tmp_path):
        # 深度嵌套触发的是 RecursionError 而不是 TOMLDecodeError：不收拾它，
        # import pet.features 会抛出一个没有路径、也没进聚合的诊断
        path = _write_package(tmp_path, "demo", "x = " + "[" * 2000 + "0" + "]" * 2000 + "\n")
        problems = _problems(module_manifest.parse_manifest, path)
        assert "不是合法 TOML" in problems and "嵌套过深" in problems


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

    def test_absolute_entry_is_rejected_by_the_entry_check_too(self, tmp_path):
        # 纵深防御：形状层已经挡掉绝对路径，但 entry_problems 是公开 seam，
        # 手工拼一份 manifest 也不能把路径拼出包根
        manifest = module_manifest.ModuleManifest(
            id="demo",
            name="示例",
            desc="一句话说明。",
            category="生活",
            batch=1,
            entry="pet." + (tmp_path / "outside" / "weather").as_posix(),
        )
        problems = module_manifest.entry_problems(manifest, _root(tmp_path))
        assert problems and "点号模块路径" in problems[0]

    def test_unparsable_toml_joins_the_aggregate(self, tmp_path):
        # 解析层的异常（这里是嵌套过深）必须进同一个聚合错误，带路径、带包名
        _write_package(tmp_path, "deep", "x = " + "[" * 2000 + "0" + "]" * 2000 + "\n")
        _write_package(tmp_path, "missing_entry", entry=False)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "deep" in problems and "嵌套过深" in problems
        assert "missing_entry" in problems

    def test_oversized_manifest_joins_the_aggregate(self, tmp_path):
        body = _MINIMAL.format(feature_id="huge") + "\n#" + "x" * module_manifest.MAX_MANIFEST_BYTES
        _write_package(tmp_path, "huge", body)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "huge" in problems and "上限" in problems

    @pytest.mark.skipif(sys.platform != "win32", reason="junction 是 Windows 目录链接")
    def test_junction_out_of_the_scan_root_is_rejected(self, tmp_path):
        """pet/<包> 指向 pet/ 外面时不能读到那份声明（装载面不认外部声明）。

        glob 会穿过 junction，所以「没有插件搜索路径」这条边界必须靠 resolve() 守，
        而不是靠 glob 本身。
        """
        root = _root(tmp_path)
        outside = tmp_path / "outside" / "weather"
        outside.mkdir(parents=True)
        (outside / "__init__.py").write_text("", encoding="utf-8")
        (outside / module_manifest.MANIFEST_NAME).write_text(
            _MINIMAL.format(feature_id="weather"), encoding="utf-8"
        )
        junction = root / "weather"
        created = subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
            capture_output=True,
        )
        if created.returncode != 0:  # 某些环境不给建目录链接，别把它当成产品失败
            pytest.skip(f"junction 建不出来：{created.stderr.decode('utf-8', 'replace')}")
        try:
            problems = _problems(module_manifest.discover, root)
        finally:
            junction.rmdir()  # 只删链接，不动指向的真实目录
        assert "扫描根" in problems and "weather" in problems
        assert (outside / module_manifest.MANIFEST_NAME).is_file()


class TestFrozenBundle:
    """冻结产物（PyInstaller onedir）里的入口校验。

    onedir 把 ``pet/*.py`` 打进 PYZ，磁盘上只剩 ``--add-data`` 带进来的
    ``module.toml``。按磁盘查入口会把每一份声明判成坏声明——``import pet.features``
    抛错、应用起不来（真实构建里已复现）。冻结环境改查模块表。
    """

    def _freeze(self, monkeypatch, table):
        """把「冻结环境 + 打包模块表」这一层换掉（真实冻结构建由 PyInstaller 探针验证）。

        ``table`` 里的模块模拟 PYZ 里的真实模块：``origin`` 非空（真实产物里是
        ``PyiFrozenLoader``）。``--add-data`` 目录造成的命名空间包另有专门用例。
        """
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(
            module_manifest,
            "_FIND_SPEC",
            lambda name: types.SimpleNamespace(origin=f"{name}/__init__.py")
            if name in table
            else None,
        )

    def test_frozen_entry_check_reads_the_module_table_not_the_disk(self, monkeypatch, tmp_path):
        self._freeze(monkeypatch, {"pet.frozen_demo": object()})
        _write_package(tmp_path, "frozen_demo", entry=False)  # 磁盘上故意没有 __init__.py
        manifests = module_manifest.discover(_root(tmp_path))
        assert [m.id for m in manifests] == ["frozen_demo"]
        assert "pet.frozen_demo" not in sys.modules  # 查表不等于 import

    def test_frozen_entry_missing_from_the_module_table(self, monkeypatch, tmp_path):
        self._freeze(monkeypatch, {"pet.other": object()})
        _write_package(tmp_path, "frozen_demo")  # 磁盘上反而有 __init__.py
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "不在冻结产物的模块表里" in problems and "frozen_demo" in problems

    def test_add_data_directory_is_not_an_entry(self, monkeypatch, tmp_path):
        """``--add-data`` 建出来的 ``pet/<包>/`` 目录会返回命名空间包 spec。

        那个 spec 的 ``origin`` 是 None、没有模块代码；按「spec 不是 None 就算存在」
        判，冻结检查对每一份带声明的包都恒真——真实 PyInstaller 产物里就是这样
        （``--add-data`` 建目录 ⇒ PEP 420 命名空间 spec）。
        """
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(
            module_manifest, "_FIND_SPEC", lambda name: types.SimpleNamespace(origin=None)
        )
        _write_package(tmp_path, "frozen_demo", entry=False)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "不在冻结产物的模块表里" in problems

    def test_unfrozen_environments_still_check_the_disk(self, monkeypatch, tmp_path):
        # 对照组：非冻结下查模块表没有意义，磁盘检查必须照旧生效
        monkeypatch.setattr(module_manifest, "_FIND_SPEC", lambda name: object())
        _write_package(tmp_path, "frozen_demo", entry=False)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "找不到对应模块" in problems

    def test_multi_level_entry_never_reaches_the_module_table(self, monkeypatch):
        """多级入口在 shape 层就被拒，``_FIND_SPEC`` 一次都不许被调用。

        这是复核缺陷的正面防线：冻结产物里 ``find_spec("pet.weather.child")``
        会先导入 ``pet.weather``（执行它的 ``__init__``），父包哨兵当场抛错。
        只要 schema 还允许两段以上，这条断言就是红的。
        """
        calls: list[str] = []

        def spy(name):
            calls.append(name)
            raise AssertionError(f"多级入口不该走到 find_spec：{name}")

        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(module_manifest, "_FIND_SPEC", spy)
        manifest = module_manifest.ModuleManifest(
            id="weather",
            name="天气",
            desc="一句话说明。",
            category="生活",
            batch=1,
            entry="pet.weather.child",
        )
        problems = module_manifest.entry_problems(manifest, PACKAGE_ROOT)
        assert problems and "直接子模块" in problems[0]
        assert calls == []

    def test_declared_multi_level_entry_fails_the_load_before_any_lookup(
        self, monkeypatch, tmp_path
    ):
        # 同一件事走装载面：声明文件里写多级入口时，discover 报的是声明错误，
        # 不是「不在冻结产物的模块表里」——说明它没走到查表那一步
        calls: list[str] = []
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(
            module_manifest, "_FIND_SPEC", lambda name: calls.append(name) or None
        )
        body = _with(_MINIMAL.format(feature_id="demo"), 'entry = "pet.demo.child"')
        _write_package(tmp_path, "demo", body, entry=False)
        problems = _problems(module_manifest.discover, _root(tmp_path))
        assert "直接子模块" in problems and "不在冻结产物的模块表里" not in problems
        assert calls == []


# ==================================================== 三、与静态清单过渡期共存
class TestStaticReconciliation:
    def test_every_builtin_module_is_declared(self):
        # 全量迁移：声明层与静态清单逐 id 相等（不只是「至少这些」）。
        # 之后新增模块也必须带 module.toml，静态清单退成纯回退层。
        assert set(DECLARED_FEATURES) == set(STATIC_FEATURES) == set(FEATURES)
        assert len(MANIFESTS) == len(FEATURES)

    def test_declaration_only_packages_carry_no_code(self):
        # 6 个模块的实现没有以 id 命名的包，声明目录里只放 module.toml：
        # 放 __init__.py 会把同名目录变成真包——``pet.vision`` 会从此解析到空包
        # 而不是 pet/vision.py（FileFinder 先看包目录再看同名 .py），等于把模块藏了。
        for feature_id in DECLARATION_ONLY:
            package = PACKAGE_ROOT / feature_id
            assert (package / module_manifest.MANIFEST_NAME).is_file(), feature_id
            assert not (package / "__init__.py").exists(), feature_id

    def test_the_declaration_only_roster_matches_the_disk(self):
        """F11：名册是**基线**，不是清单——磁盘上多一处、少一处都要红。

        两个方向都要挡：① 新出现一个只放 ``module.toml`` 的声明目录（实现散在既有
        包里），必须在 ``DECLARATION_ONLY`` 里点名，否则没人分得清它是"有意的声明
        目录"还是"包忘了写 ``__init__.py``"；② 名册里的目录一旦长出 ``__init__.py``，
        它就悄悄变成真包（``pet/vision/`` 会顶掉 ``pet/vision.py``），必须红。
        """
        on_disk = {
            path.parent.name
            for path in PACKAGE_ROOT.glob(f"*/{module_manifest.MANIFEST_NAME}")
            if not (path.parent / "__init__.py").exists()
        }
        assert on_disk == DECLARATION_ONLY

    def test_every_declared_entry_resolves_to_the_module_that_implements_it(self):
        """F11：每条 ``entry`` 都落在一支真模块上——真包是它自己，声明目录是别处。

        真包（目录里有 ``__init__.py``）的入口就是自己那个包；只放声明的目录里
        ``entry`` 指向实现它的模块，而解析结果**不许**落在自己的声明目录里（那就
        说明这个目录其实是个包，名册该改）。
        """
        for manifest in MANIFESTS:
            assert module_manifest.entry_problems(manifest, PACKAGE_ROOT) == (), manifest.id
            spec = importlib.util.find_spec(manifest.entry)
            assert spec is not None and spec.origin is not None, manifest.id
            origin = Path(spec.origin)
            assert origin.is_file(), f"{manifest.id}: entry 解析到 {origin}（不是文件）"
            package = PACKAGE_ROOT / manifest.id
            if (package / "__init__.py").is_file():
                assert origin == package / "__init__.py", manifest.id
            else:
                assert not origin.is_relative_to(package), (
                    f"{manifest.id}: entry {manifest.entry!r} 解析到声明目录里的 {origin}"
                    "——只放声明的目录不该同时是包")

    def test_single_file_module_is_not_shadowed_by_its_declaration_dir(self):
        # 声明的存在不许改变任何一条 import 的落点：pet.vision 仍是那个单文件模块。
        spec = importlib.util.find_spec("pet.vision")
        assert spec is not None and spec.origin is not None
        assert Path(spec.origin).name == "vision.py", spec.origin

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

    def test_self_requirement_cycle(self, tmp_path):
        _write_package(
            tmp_path, "demo", _MINIMAL.format(feature_id="demo") + 'requires = ["demo"]\n'
        )
        problems = _problems(features.load_declared, STATIC_FEATURES, _root(tmp_path))
        assert "依赖了自己" in problems

    @pytest.mark.parametrize(
        "edges, expected",
        [
            # 两节点环：alpha 等 beta 启用、beta 等 alpha 启用
            ({"alpha": ["beta"], "beta": ["alpha"]}, "硬依赖成环：alpha → beta → alpha"),
            # 三节点环
            (
                {"alpha": ["beta"], "beta": ["gamma"], "gamma": ["alpha"]},
                "硬依赖成环：alpha → beta → gamma → alpha",
            ),
            # 环挂在一个正常依赖链后面，同样要抓：delta 不是环成员，但引用得通
            (
                {
                    "alpha": ["beta"],
                    "beta": ["gamma"],
                    "gamma": ["alpha"],
                    "delta": ["alpha"],
                },
                "硬依赖成环：alpha → beta → gamma → alpha",
            ),
        ],
    )
    def test_requirement_cycles_are_rejected(self, tmp_path, edges, expected):
        for feature_id, deps in edges.items():
            _write_package(
                tmp_path,
                feature_id,
                _MINIMAL.format(feature_id=feature_id)
                + f'requires = [{", ".join(repr(dep) for dep in deps)}]\n',
            )
        problems = _problems(features.load_declared, STATIC_FEATURES, _root(tmp_path))
        assert expected in problems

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


def load_packaging_datas():
    """按路径加载构建期辅助脚本（``scripts/`` 不是包，import 不进来）。

    三个测试文件都要这份派生结果，所以**只有这一处实现**、别处 import 它——
    抄第二份加载器与抄第二份清单是同一个毛病。
    """
    cached = sys.modules.get("packaging_datas")
    if cached is not None and Path(getattr(cached, "__file__", "")) == PACKAGING_DATAS:
        return cached
    spec = importlib.util.spec_from_file_location("packaging_datas", PACKAGING_DATAS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["packaging_datas"] = module
    spec.loader.exec_module(module)
    return module


def _variants() -> tuple[str, ...]:
    """四个变体——**不抄第二份**：直接取 ``dynamic_hidden_imports.KNOWN_VARIANTS``。"""
    return tuple(_load_dynamic_targets().KNOWN_VARIANTS)


def _load_dynamic_targets():
    """``scripts/dynamic_hidden_imports.py``（no-chat 排除判据的单一来源）。"""
    helper = REPO / "scripts" / "dynamic_hidden_imports.py"
    cached = sys.modules.get("dynamic_hidden_imports")
    if cached is not None and Path(getattr(cached, "__file__", "")) == helper:
        return cached
    spec = importlib.util.spec_from_file_location("dynamic_hidden_imports", helper)
    module = importlib.util.module_from_spec(spec)
    sys.modules["dynamic_hidden_imports"] = module
    spec.loader.exec_module(module)
    return module


def handwritten_add_data(script: Path, *tokens: str) -> list[str]:
    """构建脚本里**手写**的 ``--add-data`` 行（含任给 token 的正文行；注释不算）。

    这些行本该由 ``scripts/packaging_datas.py`` 派生：手写一份就是第二份真相，
    改一处忘另一处不报错。四个测试文件共用这一份判据，别处 import 它。
    """
    found: list[str] = []
    for line in script.read_text(encoding="utf-8-sig").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "--add-data" in stripped and all(token in stripped for token in tokens):
            found.append(stripped)
    return found


def _no_chat_excludes(script: Path) -> set[str]:
    """构建脚本里 no-chat 变体 ``--exclude-module`` 的包集合（三端写法各解析一遍）。"""
    text = script.read_text(encoding="utf-8-sig")
    if script.suffix == ".ps1":
        line = next(line for line in text.splitlines()
                    if "$excludes = if ($noChat)" in line)
        return set(re.findall(r"'(pet\.[\w.]+)'", line))
    names: set[str] = set()
    for line in text.splitlines():
        if 'excludes="' in line:
            value = line.split('excludes="', 1)[1].split('"', 1)[0]
            names.update(part for part in value.split(",") if part)
    return names


class TestPackagingDataDerivation:
    """三端的 ``--add-data`` 由声明层派生（``scripts/packaging_datas.py``）。

    守的是起「构建全绿、产物静默缺件」那一类事故：漏一条 ``--add-data`` 不报错，
    后果只是产物里扫不到声明（静默回退静态清单）、少了样式表（退回默认观感）。
    手写时代这条事实在三个脚本里各有一份抄本，现在只有一份实现、三端取参数。
    """

    def test_every_discovered_manifest_is_shipped_by_every_variant(self):
        """缺声明：磁盘上有几份 ``module.toml``，产物里就该有几份。"""
        datas = load_packaging_datas()
        expected = {f"pet/{manifest.id}/module.toml" for manifest in MANIFESTS}
        withheld = {entry.source for entry in datas.entries() if entry.gated}
        assert withheld, "一份 chat 专属声明都没有——闸门可能被写死成常闭"
        for variant in _variants():
            shipped = {entry.source for entry in datas.entries_for(variant)
                       if entry.source.endswith("/module.toml")}
            wanted = expected if variant.endswith("-chat") else expected - withheld
            assert shipped == wanted, (
                f"{variant} 的声明集合不对：多 {sorted(shipped - wanted)}，"
                f"少 {sorted(wanted - shipped)}")

    def test_the_module_payload_beyond_the_manifest_is_shipped(self):
        """样式表、``harness_contracts`` 这类同目录载荷也必须随包（漏了不报错）。"""
        datas = load_packaging_datas()
        shipped = {entry.source: entry for entry in datas.entries_for("webm-chat")}
        for manifest in MANIFESTS:
            package = PACKAGE_ROOT / manifest.id
            for child in sorted(package.iterdir()):
                if child.name == "__pycache__" or child.suffix in (".py", ".pyc"):
                    continue
                if child.is_dir() and not any(
                        path.suffix not in (".py", ".pyc")
                        for path in child.rglob("*") if path.is_file()):
                    continue
                source = f"pet/{manifest.id}/{child.name}"
                assert source in shipped, (
                    f"{manifest.id} 的载荷 {source} 没进 --add-data："
                    "产物里会静默缺它")
                # 文件落到它所在的包目录；子目录整树落到同名相对路径
                expected = (f"pet/{manifest.id}" if child.is_file() else source)
                assert shipped[source].destination == expected

    def test_a_new_module_is_picked_up_without_touching_anything(self, tmp_path):
        """派生而不是名册：造一个带载荷的新模块，条目自己出现。

        这条是本批的核心承诺（不新增第二份目录名册）的**活性断言**：若有人把模块 id
        列表抄进 ``packaging_datas.py``，这条对合成模块就会红。
        """
        datas = load_packaging_datas()
        root = _root(tmp_path)
        _write_package(tmp_path, "brandnew")
        (root / "brandnew" / "brand_styles.qss").write_text("/* x */", encoding="utf-8")
        (root / "brandnew" / "payload").mkdir()
        (root / "brandnew" / "payload" / "shape.json").write_text("{}", encoding="utf-8")
        sources = {entry.source for entry in datas.entries(root)}
        assert {"pet/brandnew/module.toml", "pet/brandnew/brand_styles.qss",
                "pet/brandnew/payload"} <= sources

    def test_the_derivation_does_not_carry_a_second_module_roster(self):
        """脚本里不许出现模块 id 字面量：名册只能来自 ``discover``。"""
        text = PACKAGING_DATAS.read_text(encoding="utf-8")
        copied = sorted(
            manifest.id for manifest in MANIFESTS
            if f'"{manifest.id}"' in text or f"'{manifest.id}'" in text
        )
        assert not copied, (
            "scripts/packaging_datas.py 里出现了模块 id 字面量（"
            + ", ".join(copied) + "）——名册只能来自 module_manifest.discover"
        )

    def test_the_shipped_datas_materialize_a_loadable_product(self, tmp_path, monkeypatch):
        """把派生的条目真的铺成一个产物目录，再按冻结口径装载：声明集合必须完整。

        这是「缺声明」的**产物侧**判据，不需要跑一次 PyInstaller：少带一份
        ``module.toml`` ⇒ 那个模块在产物里等于没声明；带上了被排除包的声明 ⇒
        装载期直接抛错（``load_declared`` 不宽恕坏声明）。
        """
        datas = load_packaging_datas()
        withheld = set(_load_dynamic_targets().EXCLUDED_IN_NO_CHAT)
        absent = set(datas.missing_sources())
        # 先把四个变体的条目取全，再逐个冻结装载：`discover` 的入口检查会看
        # `sys.frozen`，中途翻转它会让后面几次派生被判成「入口不在模块表里」。
        plan = [(variant, datas.entries_for(variant)) for variant in _variants()]
        for variant, shipped in plan:
            product = tmp_path / f"product-{variant}" / "pet"
            product.parent.mkdir(parents=True)
            product.mkdir()
            for entry in shipped:
                source = REPO / entry.source
                if not source.exists():
                    assert entry.source in absent, entry.source
                    continue
                # 文件落进目的地目录（目的地是**目录**），子目录整树落到同名位置。
                target = tmp_path / f"product-{variant}" / entry.destination
                if source.is_dir():
                    shutil.copytree(source, target, dirs_exist_ok=True)
                else:
                    target.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target / source.name)
            if variant.endswith("-chat"):
                table = {manifest.entry for manifest in MANIFESTS}
            else:
                table = {manifest.entry for manifest in MANIFESTS
                         if manifest.entry not in withheld}
            monkeypatch.setattr(sys, "frozen", True, raising=False)
            monkeypatch.setattr(
                module_manifest, "_FIND_SPEC",
                lambda name, table=table: types.SimpleNamespace(origin=f"{name}/__init__.py")
                if name in table else None)
            loaded, specs = features.load_declared(STATIC_FEATURES, product)
            want = {manifest.id for manifest in MANIFESTS
                    if variant.endswith("-chat") or manifest.entry not in withheld}
            assert {manifest.id for manifest in loaded} == want
            assert set(specs) == want

    def test_a_declared_data_root_that_is_missing_is_reported(self, tmp_path):
        """``bundled_data`` 指向不存在的路径：仍旧生成条目（今天的 PyInstaller 行为），
        但要在构建日志里点名——否则「产物里没有技能」只能靠用户报上来。"""
        datas = load_packaging_datas()
        root = _root(tmp_path)
        path = _write_package(tmp_path, "needy")
        original = path.read_text(encoding="utf-8")
        path.write_text(original + 'bundled_data = ["assets/not-there"]\n',
                        encoding="utf-8")
        assert "assets/not-there" in {entry.source for entry in datas.entries(root)}
        assert datas.missing_sources(root) == ("assets/not-there",)


class TestChatGating:
    """no-chat 变体不许带 chat/助手的声明与载荷（2026-10-24 构建阻断的根因）。"""

    def test_no_chat_variants_withhold_the_excluded_packages(self):
        datas = load_packaging_datas()
        excluded = tuple(_load_dynamic_targets().EXCLUDED_IN_NO_CHAT)

        def belongs_to_excluded(entry) -> bool:
            """条目落在被排除的包里：看归属模块，也看来源路径（数据根在包目录之外）。"""
            if entry.owner and any(entry.owner == name.rsplit(".", 1)[-1]
                                   for name in excluded):
                return True
            return any(entry.source == name.replace(".", "/")
                       or entry.source.startswith(name.replace(".", "/") + "/")
                       for name in excluded)

        for variant in _variants():
            leaked = sorted(entry.source for entry in datas.entries_for(variant)
                            if belongs_to_excluded(entry))
            if variant.endswith("-chat"):
                assert leaked, f"{variant} 应当带上被排除包的声明，实际一条都没有"
            else:
                assert not leaked, (
                    f"{variant} 带上了 no-chat 排除包的声明/载荷：{leaked}——"
                    "产物里会出现只有 module.toml、没有 __init__.py 的目录，"
                    "load_declared 会判声明是坏声明，主进程与 --settings 都起不来")

    def test_the_gate_and_the_exclude_flags_are_the_same_single_source(self):
        """漂移守卫：三端脚本的 ``--exclude-module`` 与派生闸门必须同一集合。"""
        targets = _load_dynamic_targets()
        expected = set(targets.EXCLUDED_IN_NO_CHAT)
        for name, script in BUILD_SCRIPTS.items():
            assert _no_chat_excludes(script) == expected, (
                f"{name} 的 no-chat 排除清单 {sorted(_no_chat_excludes(script))} 与 "
                f"dynamic_hidden_imports.EXCLUDED_IN_NO_CHAT {sorted(expected)} 不一致："
                "闸门与 --exclude-module 一旦分叉，那份变体的产物就起不来或静默缺声明")

    def test_the_withheld_set_is_exactly_the_excluded_packages(self):
        """两边都要红：包被排掉却仍带声明（起不来）、包没被排掉却抽走声明（静默回退）。"""
        datas = load_packaging_datas()
        excluded = set(_load_dynamic_targets().EXCLUDED_IN_NO_CHAT)
        chat_only = {entry.owner for entry in datas.entries() if entry.gated}
        assert chat_only == {manifest.id for manifest in MANIFESTS
                             if manifest.entry in excluded}, (
            "被抽走的模块集合与 EXCLUDED_IN_NO_CHAT 对不上"
            f"（抽走：{sorted(chat_only)}／排除：{sorted(excluded)}）")


class TestThreePlatformLayout:
    """三端布局：分隔符、路径风格、取参数的位置，以及 .spec 的归属。"""

    def test_each_platform_gets_its_own_separator_and_path_style(self):
        datas = load_packaging_datas()
        for platform, separator in datas.SEPARATORS.items():
            arguments = datas.add_data_args("webm-chat", platform)
            assert len(arguments) % 2 == 0
            pairs = arguments[1::2]
            assert pairs
            for pair in pairs:
                assert pair.count(separator) == 1, (
                    f"{platform} 的 {pair} 分隔符不是唯一一个 {separator!r}")
                if platform == "windows":
                    assert "\\" in pair and "/" not in pair, pair
                else:
                    assert "/" in pair and "\\" not in pair, pair

    def test_all_three_build_scripts_take_the_datas_from_the_single_source(self):
        for name, script in BUILD_SCRIPTS.items():
            text = script.read_text(encoding="utf-8-sig")
            if name == "windows":
                assert "packaging_datas.py --variant $Variant --platform windows" in text
                command = text[text.index("python -m PyInstaller"):text.index("$entry\n")]
                assert "@declarationData" in command, (
                    "单源清单没进 PyInstaller 的参数向量（@declarationData 不在命令里）")
            else:
                assert (f'packaging_datas.py --variant "$variant" \\\n'
                        f"            --platform {name}" in text), (
                    f"{name} 构建脚本没有从 scripts/packaging_datas.py 取声明型数据")
                block = text[text.index("args=("):text.index(")\n", text.index("args=("))]
                assert '"${DECLARATION_DATA[@]}"' in block, (
                    f"{name} 的单源清单没进 args 数组")

    def test_the_build_scripts_do_not_keep_a_second_copy_of_the_datas(self):
        """手写的 ``--add-data … module.toml`` 行必须归零（三份抄本正是漂移来源）。"""
        for name, script in BUILD_SCRIPTS.items():
            handwritten = handwritten_add_data(script, "module.toml")
            assert not handwritten, (
                f"{name} 里仍有手写的声明数据行（{handwritten}）——"
                "只能从 scripts/packaging_datas.py 取")

    def test_the_spec_files_are_byproducts_and_no_build_reads_them(self):
        """``*.spec`` 是 PyInstaller 的产物，不是源——谁把它当源，改它就不进构建。

        2026-11-24 的 model_catalog 事故就是这个形状：四个 `dsh-pet-standalone-*.spec`
        里补了 `--add-data`、守卫也绿了，而真正被打包的那份清单在构建脚本里，产物照样缺。

        也不许用 ``--specpath`` 把它们挪进构建目录：PyInstaller 6.x 按 **spec 所在
        目录**解析相对的 ``--add-data`` 源（不是 cwd）。实测 ``--specpath out/spec`` +
        ``--add-data "data:data"`` 直接
        ``ERROR: Unable to find '…/out/spec/data'``——挪位置必须连带把每个数据源改成
        绝对路径，那是要真跑一次构建才能验收的改动。
        """
        ignored = {line.strip().rstrip("/") for line in
                   (REPO / ".gitignore").read_text(encoding="utf-8-sig").splitlines()
                   if line.strip() and not line.strip().startswith("#")}
        assert "*.spec" in ignored, "`.gitignore` 不再挡住 *.spec：生成物会混进版本控制"
        for name, script in BUILD_SCRIPTS.items():
            body = [line.strip() for line in
                    script.read_text(encoding="utf-8-sig").splitlines()
                    if line.strip() and not line.strip().startswith("#")]
            touching = [line for line in body if ".spec" in line]
            assert not touching, (
                f"{name} 有非注释行碰到 .spec（{touching}）——.spec 是产物，不是构建输入")
            relocating = [line for line in body if "--specpath" in line]
            assert not relocating, (
                f"{name} 用了 --specpath（{relocating}）：PyInstaller 会把相对的 "
                "--add-data 源按 spec 目录解析，整套数据行会指向不存在的路径（实测硬报错）")


class TestChatBuildProbe:
    """``_chat_available`` 回答的是「产物里真有 chat 模块」，不是「pet/chat 目录在」。

    设置进程用它决定 ``include_ai``（AI 设置页要不要构造）。真实缺陷现场：no-chat
    产物里 ``--add-data`` 只带进了 ``pet/chat/module.toml``，``pet/chat/__init__.py``
    在 PYZ 之外根本不存在；``find_spec`` 照样返回一个 spec（PEP 420 命名空间包，
    ``origin``/``loader`` 都是 None），旧判据「spec 不是 None」于是把缺模块的产物
    判成「有 chat」。
    """

    def _namespace_tree(self, tmp_path: Path) -> Path:
        """造一份「no-chat 产物」的 pet/chat：目录里只有 module.toml，没有代码。"""
        tmp_pet = tmp_path / "pet"
        (tmp_pet / "chat").mkdir(parents=True)
        (tmp_pet / "chat" / module_manifest.MANIFEST_NAME).write_text(
            _MINIMAL.format(feature_id="chat"), encoding="utf-8"
        )
        return tmp_pet

    def test_namespace_only_directory_is_not_a_chat_build(self, tmp_path, monkeypatch):
        import pet as pet_package

        from pet.__main__ import _chat_available

        tmp_pet = self._namespace_tree(tmp_path)
        monkeypatch.setattr(pet_package, "__path__", [str(tmp_pet)])
        monkeypatch.delitem(sys.modules, "pet.chat", raising=False)
        # 先证明这就是缺陷现场：查表拿到的是命名空间 spec（origin 为空）
        spec = importlib.util.find_spec("pet.chat")
        assert spec is not None and spec.origin is None
        assert _chat_available() is False

    def test_a_real_chat_package_is_a_chat_build(self, tmp_path, monkeypatch):
        import pet as pet_package

        from pet.__main__ import _chat_available

        tmp_pet = self._namespace_tree(tmp_path)
        (tmp_pet / "chat" / "__init__.py").write_text("", encoding="utf-8")
        monkeypatch.setattr(pet_package, "__path__", [str(tmp_pet)])
        monkeypatch.delitem(sys.modules, "pet.chat", raising=False)
        assert _chat_available() is True

    def test_missing_package_is_not_a_chat_build(self, monkeypatch):
        from pet.__main__ import _chat_available

        monkeypatch.setattr(module_manifest, "_FIND_SPEC", lambda name: None)
        assert _chat_available() is False


class TestNoChatProductBoot:
    """no-chat 产物能不能起得来：装载面（主进程与 --settings 都先过它）。

    这是本 PR 那个构建阻断的正面回归。修的是**构建输入**（no-chat 变体不再带 chat
    的声明），不是装载面的异常策略：一份指向「模块表里没有的入口」的声明，装载期
    照旧必须抛错——那才是真正的坏声明，吞掉它等于把「点了没反应」藏起来。
    """

    def _product_tree(self, tmp_path: Path, *, with_chat_manifest: bool) -> Path:
        """按某个变体实际打进去的声明造一份产物目录（文件内容是仓里那 16 份原样）。

        chat 变体带 16 份，no-chat 变体带 15 份——后者正是修复后的构建参数。
        """
        product_root = tmp_path / "pet"
        for manifest in MANIFESTS:
            if manifest.id == "chat" and not with_chat_manifest:
                continue
            target = product_root / manifest.id
            target.mkdir(parents=True)
            (target / module_manifest.MANIFEST_NAME).write_bytes(
                (PACKAGE_ROOT / manifest.id / module_manifest.MANIFEST_NAME).read_bytes()
            )
        return product_root

    def _freeze_without_chat(self, monkeypatch):
        """冻结产物里除 ``pet.chat`` 外的每个入口都在模块表里（no-chat 变体的 PYZ）。"""
        table = {manifest.entry for manifest in MANIFESTS if manifest.id != "chat"}
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(
            module_manifest,
            "_FIND_SPEC",
            lambda name: types.SimpleNamespace(origin=f"{name}/__init__.py")
            if name in table
            else None,
        )

    def test_no_chat_product_loads_its_declarations(self, monkeypatch, tmp_path):
        self._freeze_without_chat(monkeypatch)
        root = self._product_tree(tmp_path, with_chat_manifest=False)
        loaded, specs = features.load_declared(STATIC_FEATURES, root)
        assert "chat" not in {manifest.id for manifest in loaded}
        assert "chat" not in specs
        # 静态层仍在：运行期模块表照旧有 chat（它只是打不进这个变体）
        assert "chat" in STATIC_FEATURES

    def test_shipping_the_chat_declaration_still_fails_loudly(self, monkeypatch, tmp_path):
        """复现修复前的产物：chat 的声明在、``pet.chat`` 不在模块表里 ⇒ 装载期抛错。

        这条钉的是「别把异常策略一起改掉」：本 PR 的修法是**不把声明打进去**，
        不是让装载器宽恕坏声明。若哪天它变绿，说明 declared 入口检查被放松了，
        而那种放松会让"打包漏了模块"永久静默。
        """
        self._freeze_without_chat(monkeypatch)
        root = self._product_tree(tmp_path, with_chat_manifest=True)
        problems = _problems(features.load_declared, STATIC_FEATURES, root)
        assert "不在冻结产物的模块表里" in problems and "chat" in problems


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
