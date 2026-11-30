# -*- coding: utf-8 -*-
"""打包守卫（三端）：运行期才按字符串解析的模块，必须进 PyInstaller 的模块图。

**这条守卫守的是一起发布阻塞（2026-11-01，Astra）**：`build_onedir.ps1` 的
`$lazySeamHidden` 补齐之后，Linux / macOS 两个构建脚本**从来没带过**
`pet.context_menus.modern` 与 `pet.assistant.*` 那 16 个目标。后果不是"某个功能
置灰"，而是**冻结包一启动就崩**：主窗构造路径上有
`from .context_menus import build_modern_menu`，而 `pet/context_menus/__init__.py`
是 PEP 562 `__getattr__` + `import_module(".modern")`，PyInstaller 的静态分析看不见
这个字符串 ⇒ `ModuleNotFoundError: No module named 'pet.context_menus.modern'`。

所以「动态导入目标」只能有**一份**清单（`scripts/dynamic_hidden_imports.py`），
三端构建脚本都从它取 `--hidden-import` 参数；本守卫把三端绑在同一份清单上，钉五件事：

1. **单源覆盖源码**：`pet/` 里所有动态导入目标（`lazy_module("…")` 字面量、PEP 562
   的 `_LAZY_ATTRS` 表）都在清单里。测试侧**自己扫一遍**（不复用产品实现），两边
   对不上就红——漏登记与扫描器退化都要当场看见。
2. **清单里的每一项都真是模块**：拼错、搬家的模块名在这里红，而不是等到打包后
   第一次打开对应界面。
3. **变体归属正确**：no-chat 变体 `--exclude-module pet.chat pet.assistant`，所以
   chat 专属目标必须落在这两个包里；三端脚本的排除清单与变体名也必须和单源一致。
4. **三端脚本都真的从单源取参数**：只「写了变量」不算——必须进 PyInstaller 的参数
   向量；而且**不许**再在脚本里抄一份字面量清单（抄一份就是下一起 Linux/macOS 事故）。
5. **静态模拟冻结包**：把「入口出发的静态可达模块 ∪ 该变体的 hidden-import」当成
   PyInstaller 会装进 PYZ 的模块图，要求**每个变体的每个动态目标都在图里**。
   这条在修之前对 Linux / macOS 是红的（缺 16 个），也正是发布包里那次崩溃的形状。

为什么不用"跑一次真实的三端构建"来验：一次 onedir 构建 30 分钟起、要三台机器，
而缺陷的成因是**构建参数**，静态模拟就能判死；真实产物侧的门另有
`scripts/verify_rapidocr_models.py --app-dir`（OCR 那两个目标）兜着。
"""

from __future__ import annotations

import ast
import functools
import importlib.util
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PET = REPO / "pet"
HELPER = REPO / "scripts" / "dynamic_hidden_imports.py"
SCRIPTS = {
    "windows": REPO / "scripts" / "build_onedir.ps1",
    "linux": REPO / "scripts" / "build_linux.sh",
    "macos": REPO / "scripts" / "build_macos.sh",
}
#: 变体 → 冻结入口（与三端脚本里的 entry 一一对应）。
ENTRIES = {
    "webm-chat": REPO / "packaging" / "pet_entry.py",
    "webm": REPO / "packaging" / "pet_entry_no_chat.py",
    "gif-chat": REPO / "packaging" / "pet_entry.py",
    "gif": REPO / "packaging" / "pet_entry_no_chat.py",
}
VARIANTS = tuple(ENTRIES)


# ------------------------------------------------------------ 单源加载与测试侧扫描


def _load_helper():
    """按路径加载构建期辅助脚本（``scripts/`` 不是包，import 不进来）。"""
    assert HELPER.is_file(), (
        f"三端共用的动态导入目标清单不见了：{HELPER.relative_to(REPO).as_posix()}"
    )
    spec = importlib.util.spec_from_file_location("dynamic_hidden_imports", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["dynamic_hidden_imports"] = module
    spec.loader.exec_module(module)
    return module


def _module_name_of(path: Path) -> str:
    """``pet/a/b/__init__.py`` → ``pet.a.b``；``pet/a/c.py`` → ``pet.a.c``。"""
    parts = list(path.relative_to(REPO).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _scan_dynamic_targets(root: Path) -> set[str]:
    """测试侧**独立**扫一遍动态导入目标（故意不复用产品实现）。

    两类动态 seam：
    * ``lazy_module("pet.x.y")`` —— 字符串只在运行期变成 import；
    * PEP 562 的 ``_LAZY_ATTRS = {名字: ".子模块"}`` —— ``__getattr__`` 里
      ``import_module(相对名, __name__)``，静态分析同样看不见。
    """
    return set(_scan_cached(root))


@functools.lru_cache(maxsize=None)
def _scan_cached(root: Path) -> frozenset[str]:
    """真扫一遍（按 root 缓存：8 个变体组合不该把整棵树解析 8 次）。"""
    targets: set[str] = set()
    for path in sorted(root.rglob("*.py")):
        try:
            source = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        # 便宜的预筛（与下面两条 AST 判据等价：都只认这两个字面 token）
        if "lazy_module(" not in source and "_LAZY_ATTRS" not in source:
            continue
        try:
            tree = ast.parse(source, filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        package = _module_name_of(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name != "lazy_module" or not node.args:
                    continue
                arg = node.args[0]
                if (isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                        and "." in arg.value):
                    targets.add(arg.value)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                names = node.targets if isinstance(node, ast.Assign) else [node.target]
                if not any(isinstance(t, ast.Name) and t.id == "_LAZY_ATTRS" for t in names):
                    continue
                table = node.value
                if not isinstance(table, ast.Dict):
                    continue
                for value in table.values:
                    if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                        continue
                    relative = value.value
                    # 绝对名照抄，相对名（".modern"）拼在所在包上——与 __getattr__ 一致
                    targets.add(relative if not relative.startswith(".")
                                else package + relative)
    return frozenset(targets)


# ------------------------------------------------------------ 静态模块图（模拟 PYZ）


@functools.lru_cache(maxsize=None)
def _module_paths() -> dict[str, Path]:
    return {_module_name_of(path): path for path in PET.rglob("*.py")}


@functools.lru_cache(maxsize=None)
def _resolved_imports(path: Path) -> frozenset[str]:
    """一个源文件里出现的全部静态 import 目标（含条件/函数级；未按模块表过滤）。

    过度近似是刻意的：条件分支、函数体、``try:`` 里的 import 都算进来，因为
    ``modulegraph`` 也是这样走的。
    """
    module = _module_name_of(path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError):
        return frozenset()
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                climb = node.level - 1
                if climb >= len(parts):
                    continue
                base = ".".join(parts[:len(parts) - climb])
                if node.module:
                    base = f"{base}.{node.module}"
            else:
                if not node.module:
                    continue
                base = node.module
            found.add(base)
            # `from X import y`：y 可能是子模块（PyInstaller 会跟进去），也可能是属性
            found.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return frozenset(found)


@functools.lru_cache(maxsize=None)
def _static_reachable(entry: Path) -> frozenset[str]:
    """从冻结入口出发，静态可达的 ``pet.*`` 模块（= PyInstaller 自己看得见的那些）。

    入口在 ``packaging/`` 里，不是包，只认绝对导入；之后一律按模块图 BFS。
    """
    seed: set[str] = set()
    for node in ast.walk(ast.parse(entry.read_text(encoding="utf-8"), filename=str(entry))):
        if isinstance(node, ast.Import):
            seed.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            seed.add(node.module)
            seed.update(f"{node.module}.{alias.name}" for alias in node.names
                        if alias.name != "*")
    paths = _module_paths()
    known = set(paths)
    reached: set[str] = set()
    queue = [name for name in seed if name in known]
    while queue:
        name = queue.pop()
        if name in reached:
            continue
        reached.add(name)
        path = paths.get(name)
        if path is None:
            continue
        queue.extend((set(_resolved_imports(path)) & known) - reached)
    return frozenset(reached)


# ------------------------------------------------------------ 脚本里的 hidden-import


def _literal_hidden_imports(text: str) -> set[str]:
    """脚本里**直接写着**的 hidden-import 模块名（OCR 那一族仍走这条路）。"""
    windows = set(re.findall(r"--hidden-import['\"]?\s*,\s*['\"]([^'\"]+)['\"]", text))
    shell = set(re.findall(r"--hidden-import\s+([A-Za-z_][\w.]*)", text))
    return windows | shell


def _single_source_wiring(platform: str, text: str, variant: str) -> set[str]:
    """该平台脚本是否真的从单源取参数；是则返回它为该变体拿到的目标。

    只写变量不算：参数必须真的进了 PyInstaller 的参数向量（Windows 是 ``@``
    splat，shell 是 ``"${…[@]}"`` 展开）。
    """
    helper = _load_helper()
    if platform == "windows":
        assert "dynamic_hidden_imports.py --variant $Variant" in text, (
            "build_onedir.ps1 没有从 scripts/dynamic_hidden_imports.py 取动态导入目标"
        )
        command = text[text.index("python -m PyInstaller"):text.index("$entry\n")]
        assert "@dynamicHidden" in command, (
            "单源清单没进 PyInstaller 的参数向量（@dynamicHidden 不在命令里）"
        )
    else:
        assert 'dynamic_hidden_imports.py --variant "$variant"' in text, (
            f"{platform} 构建脚本没有从 scripts/dynamic_hidden_imports.py 取动态导入目标"
        )
        args_block = text[text.index("args=("):text.index(")\n", text.index("args=("))]
        assert '"${DYNAMIC_HIDDEN[@]}"' in args_block, (
            f"{platform} 的单源清单没进 args 数组（\"${{DYNAMIC_HIDDEN[@]}}\" 不在里面）"
        )
    return set(helper.targets_for(variant))


# ------------------------------------------------------------ 一、单源本身


class TestSingleSource:
    def test_scan_actually_finds_targets(self):
        """扫描器退化（正则/AST 改坏）时，后面的"全覆盖"会变成空集假绿。"""
        targets = _scan_dynamic_targets(PET)
        assert "pet.context_menus.modern" in targets, (
            "扫描器没认出 pep/context_menus 的 PEP 562 动态目标——守卫正在失去意义"
        )
        assert any(t.startswith("pet.assistant.") for t in targets), (
            "扫描器没认出 pet/assistant/panel.py 的 lazy_module 目标"
        )

    def test_every_dynamic_target_is_declared(self):
        """源码里的动态目标必须在**唯一那份**清单里（测试侧独立扫描对账）。"""
        helper = _load_helper()
        declared = set(helper.ALWAYS_TARGETS) | set(helper.CHAT_ONLY_TARGETS)
        missing = sorted(_scan_dynamic_targets(PET) - declared)
        assert not missing, (
            "这些模块只在运行期按字符串导入，冻结包会缺模块：\n  "
            + "\n  ".join(missing)
            + "\n把它们登记进 scripts/dynamic_hidden_imports.py"
              "（no-chat 变体排除的包里的目标放 CHAT_ONLY_TARGETS）。\n"
            "另外：测试侧扫描与产品实现必须一致——"
            f"产品实现扫出 {sorted(helper.scan_targets(PET))}"
        )

    def test_the_helper_scanner_and_the_test_scanner_agree(self):
        """两份扫描（产品侧 / 测试侧）必须对同一棵树得出同一答案。"""
        helper = _load_helper()
        assert set(helper.scan_targets(PET)) == _scan_dynamic_targets(PET)

    def test_declared_targets_are_real_modules(self):
        """拼错一个模块名等于没登记：这里当场红，不用等打包后第一次打开界面。"""
        helper = _load_helper()
        known = set(_module_paths())
        declared = set(helper.ALWAYS_TARGETS) | set(helper.CHAT_ONLY_TARGETS)
        unknown = sorted(declared - known)
        assert not unknown, (
            "清单里的这些名字不是真实模块（拼错或搬家了）：\n  " + "\n  ".join(unknown)
        )

    def test_chat_only_targets_live_in_a_package_no_chat_variants_exclude(self):
        """chat 专属目标必须落在 no-chat 变体排除的包里，否则该变体静默缺模块。"""
        helper = _load_helper()
        prefixes = tuple(helper.EXCLUDED_IN_NO_CHAT)
        stray = sorted(t for t in helper.CHAT_ONLY_TARGETS
                       if not t.startswith(prefixes))
        assert not stray, (
            "这些目标被标成 chat 专属，却不在 no-chat 变体排除的包里"
            f"（{', '.join(prefixes)}）——no-chat 变体会缺它们：\n  " + "\n  ".join(stray)
        )

    def test_variant_scoping_matches_the_three_scripts(self):
        """变体名 / 排除清单 / NoChat 标记：三端脚本与单源必须同一套口径。"""
        helper = _load_helper()
        assert tuple(helper.KNOWN_VARIANTS) == VARIANTS, (
            "单源的变体表与三端脚本的变体不一致——按变体名判 chat 归属会判错"
        )
        excluded = ", ".join(helper.EXCLUDED_IN_NO_CHAT)
        for platform, script in SCRIPTS.items():
            text = script.read_text(encoding="utf-8-sig")
            if platform == "windows":
                assert "@('--exclude-module', 'pet.chat', '--exclude-module', 'pet.assistant')" in text, (
                    "build_onedir.ps1 的 no-chat 排除清单变了，单源的目标归属需要同步"
                )
                for variant in VARIANTS:
                    no_chat = not variant.endswith("-chat")
                    row = re.search(rf"'{re.escape(variant)}'\s*=\s*@\{{([^}}]*)\}}", text)
                    assert row is not None, f"变体表里找不到 {variant}"
                    assert ("NoChat = $true" in row.group(1)) is no_chat, (
                        f"变体 {variant} 的 NoChat 标记与名字里的 -chat 后缀不一致"
                    )
            else:
                assert 'excludes="pet.chat,pet.assistant"' in text, (
                    f"{platform} 构建脚本的 no-chat 排除清单变了（期望 {excluded}），"
                    "单源的目标归属需要同步"
                )

    def test_scanner_sees_a_synthetic_dynamic_module(self, tmp_path):
        """在合成树上验扫描器（不靠真实仓库恰好命中）。"""
        helper = _load_helper()
        package = tmp_path / "pet" / "demo"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text(
            '_LAZY_ATTRS = {"thing": ".heavy"}\n', encoding="utf-8")
        (package / "panel.py").write_text(
            'mod = lazy_module("pet.demo.jobs")\n', encoding="utf-8")
        assert set(helper.scan_targets(tmp_path / "pet")) == {
            "pet.demo.heavy", "pet.demo.jobs",
        }

    def test_variant_output_is_fail_closed(self):
        """未知变体必须报错，不许猜（猜错方向就是"少了 16 个模块"）。"""
        helper = _load_helper()
        with pytest.raises(ValueError):
            helper.targets_for("webm-chat-plus")
        # 已知变体：chat 全带、no-chat 只带非排除包的
        assert "pet.context_menus.modern" in helper.targets_for("webm")
        assert "pet.context_menus.modern" in helper.targets_for("webm-chat")
        assert not any(t.startswith("pet.assistant.")
                       for t in helper.targets_for("webm"))
        assert any(t.startswith("pet.assistant.")
                   for t in helper.targets_for("webm-chat"))

    def test_hidden_import_args_pair_each_module(self):
        helper = _load_helper()
        args = helper.hidden_import_args("webm-chat")
        assert args[0] == "--hidden-import"
        assert len(args) == 2 * len(helper.targets_for("webm-chat"))


# ------------------------------------------------------------ 二、三端脚本接线


class TestBuildWiring:
    @pytest.mark.parametrize("platform", sorted(SCRIPTS))
    def test_scripts_take_the_list_from_the_single_source(self, platform):
        text = SCRIPTS[platform].read_text(encoding="utf-8-sig")
        helper = _load_helper()
        assert "dynamic_hidden_imports.py --check" in text, (
            f"{platform} 构建脚本没有在打包前跑单源自检（--check）"
        )
        for variant in VARIANTS:
            got = _single_source_wiring(platform, text, variant)
            assert set(got) == set(helper.targets_for(variant))

    @pytest.mark.parametrize("platform", sorted(SCRIPTS))
    def test_scripts_do_not_keep_a_second_copy_of_the_list(self, platform):
        """抄第二份清单就是下一起事故：Linux/macOS 缺 16 个目标正是这么来的。"""
        text = SCRIPTS[platform].read_text(encoding="utf-8-sig")
        helper = _load_helper()
        declared = set(helper.ALWAYS_TARGETS) | set(helper.CHAT_ONLY_TARGETS)
        copied = sorted(
            name for name in declared
            if f"'--hidden-import', '{name}'" in text or f"--hidden-import {name}" in text
        )
        assert not copied, (
            f"{platform} 构建脚本里又写死了一份动态目标清单（{', '.join(copied)}）；"
            "只能从 scripts/dynamic_hidden_imports.py 取"
        )

    @pytest.mark.parametrize("platform", ["linux", "macos"])
    def test_posix_scripts_use_a_portable_mktemp_template(self, platform):
        """BSD/macOS ``mktemp`` 必须带模板：裸 ``mktemp`` 在 Linux 绿、在 macOS 构建即失败。

        这条不测动态导入本身，但守护同一个"本地/CI 看起来绿、换一台机器就红"的形状：
        参数文件是用 ``mktemp`` 建的，两个 shell 脚本都要显式给 ``${TMPDIR:-/tmp}/…XXXXXX``。
        """
        text = SCRIPTS[platform].read_text(encoding="utf-8-sig")
        assert 'mktemp "${TMPDIR:-/tmp}/dsh-pet-dynamic-hidden.XXXXXX"' in text, (
            f"{platform} 的临时参数文件用了不可移植的裸 mktemp（BSD/macOS 要求模板）"
        )
        assert 'dynamic_args_file="$(mktemp)"' not in text


# ------------------------------------------------------------ 三、静态模拟冻结包


class TestFrozenModuleGraph:
    @pytest.mark.parametrize("platform", sorted(SCRIPTS))
    @pytest.mark.parametrize("variant", VARIANTS)
    def test_variant_module_graph_covers_every_dynamic_target(self, platform, variant):
        """冻结包缺模块的那条判据：动态目标必须真在"会被装进 PYZ"的集合里。

        集合 = 入口出发的**静态可达**模块 ∪ 该变体拿到的 hidden-import（含单源）。
        缺一个，运行时就是 ``ModuleNotFoundError``——主窗构造时那条
        ``build_modern_menu`` 属于"一启动就崩"，助手那批属于"第一次打开那一页才崩"。
        """
        helper = _load_helper()
        text = SCRIPTS[platform].read_text(encoding="utf-8-sig")
        frozen = (set(_static_reachable(ENTRIES[variant]))
                  | _literal_hidden_imports(text)
                  | _single_source_wiring(platform, text, variant))
        chat = variant.endswith("-chat")
        prefixes = tuple(helper.EXCLUDED_IN_NO_CHAT)
        required = {
            target for target in _scan_dynamic_targets(PET)
            if chat or not target.startswith(prefixes)
        }
        missing = sorted(required - frozen)
        assert not missing, (
            f"{platform} 的 {variant} 变体冻结后会缺这些模块"
            f"（{len(missing)} 个）：\n  " + "\n  ".join(missing)
            + "\n补法：登记进 scripts/dynamic_hidden_imports.py 并让构建脚本从它取参数"
        )
