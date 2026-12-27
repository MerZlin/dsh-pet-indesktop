# -*- coding: utf-8 -*-
"""三端共用的「动态导入目标」清单：PyInstaller ``--hidden-import`` 的唯一真相源。

**为什么会有这个文件（2026-11-01，Astra 发布阻塞）**：2026-10-30 的启动提速把两处
import 改成运行期按字符串解析——``pet/context_menus/__init__.py`` 用 PEP 562
``__getattr__`` + ``import_module(".modern")``，``pet/assistant/panel.py`` 用
``heavy_imports.lazy_module("pet.assistant.X")`` 挡住顶层 import。PyInstaller 的静态
分析从入口出发看不见这些字符串，只有 ``--hidden-import`` 能把目标推进模块图。

当时只有 Windows 的 ``build_onedir.ps1`` 补了清单（``$lazySeamHidden``），Linux /
macOS 两个 shell 脚本一条都没带。后果不是"某个功能置灰"，而是**冻结包一启动就崩**：
主窗构造路径上的 ``from .context_menus import build_modern_menu`` 走 ``__getattr__``
⇒ ``ModuleNotFoundError: No module named 'pet.context_menus.modern'``；助手那一批
目标则更隐蔽（打开助手不崩，第一次用到任务记录/搜索/计划卡/Harness 会话才崩）。

所以清单**只能有一份**：三个构建脚本（``build_onedir.ps1`` / ``build_linux.sh`` /
``build_macos.sh``）都从这里取参数，不再各自维护字面量列表。三个出口：

* ``--variant <名字>``：为某个变体输出 PyInstaller 参数（一行一个，``--hidden-import``
  与模块名交替）。**未知变体一律报错**——猜错方向就是"少了 16 个模块"。
* ``--check``：在 PyInstaller 起跑前做一次自检，把"源码里有、清单里没有"的动态目标
  报成构建失败（fail-closed：缺模块的包不该能被打出来）。
* ``--list``：打印清单（排查用）。

判据（模块名）来自本文件的两张表，**不抄第二份**；"这份表还覆盖源码吗"由
``scan_targets`` 现算，并由 ``tests/test_onedir_lazy_imports.py`` 用**独立**的第二次
扫描对账（产品侧扫错、或有人加了新惰性目标忘记登记，两条路都会红）。

变体归属只有一条规则：no-chat 变体在三个脚本里都 ``--exclude-module pet.chat
pet.assistant``，所以**落在这两个包里的目标只给 chat 变体**。``problems()`` 会拒收
"标成 chat 专属却不在排除包里"的条目——那会让 no-chat 变体静默缺模块。

本文件必须保持 **stdlib-only、零 Qt、零产品 import**：它在任何构建环境（含刚 clone
的干净机器）里都要能跑，而且只做 AST 读文件、不执行产品代码。

这个清单不重复 OCR 那一对（``pet.screen_capture.ocr`` / ``ocr_worker``）：它们的
判据在 ``pet/screen_capture/ocr.py::BUNDLE_MODULES``（构建脚本的 ``RAPIDOCR_HIDDEN``
＋产物侧的 ``verify_rapidocr_models.py --app-dir`` 已经把它们钉死了），登记在这里
等于抄第二份。
"""
from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

#: no-chat 变体在三个构建脚本里都 ``--exclude-module`` 掉的包前缀。
#: 落在这里面的动态目标只能给 chat 变体（否则 no-chat 变体缺模块）。
EXCLUDED_IN_NO_CHAT = ("pet.chat", "pet.assistant")

#: 四个变体（与三端构建脚本、``packaging/dsh-pet.iss`` 的变体表同一套名字）。
#: chat 归属只按名字里的 ``-chat`` 后缀判，与脚本的 NoChat 标记互为印证
#: （守卫：``tests/test_onedir_lazy_imports.py``）。
KNOWN_VARIANTS = ("webm-chat", "webm", "gif-chat", "gif")

#: **所有变体**都必须带上的动态目标。
#: ``pet.context_menus.modern``：PEP 562 ``__getattr__`` 里
#: ``import_module(".modern", __name__)``；``pet/context_menu.py`` 顶层
#: ``from .context_menus import build_modern_menu`` 一执行就走到它 ⇒ 缺它主窗启动即崩。
ALWAYS_TARGETS = (
    "pet.context_menus.modern",
)

#: **只有 chat 变体**带的动态目标（``pet.chat`` / ``pet.assistant`` 在 no-chat 变体里
#: 被整包排除，再 hidden-import 与排除清单自相矛盾）。
#:
#: ``pet/assistant/panel.py`` 里 ``heavy_imports.lazy_module("…")`` 的**全部**字面量
#: 都在这里。必须覆盖全部而不是"当前用到的几个"：少一个，冻结包在第一次打开
#: 对应界面（任务记录 / 会话搜索 / 计划卡 / Harness 会话…）时才 ``ModuleNotFoundError``，
#: 源码测试全绿、启动冒烟也看不到。
CHAT_ONLY_TARGETS = (
    "pet.assistant.context_spill",
    "pet.assistant.turn_journal",
    "pet.assistant.plan",
    "pet.assistant.plan_card",
    "pet.assistant.plan_mode",
    "pet.assistant.plan_view",
    "pet.assistant.jobs",
    "pet.assistant.jobs_ui",
    "pet.assistant.session_search",
    "pet.assistant.search_ui",
    "pet.assistant.ask_card",
    "pet.assistant.terminal_report",
    "pet.assistant.turn",
    "pet.assistant.usage",
    "pet.assistant.conversation_usage",
    "pet.assistant.work_record",
    # R2 接线（2026-11-05）加的两个：Harness 引擎的接线层与会话导航索引。两者都是
    # `pet/assistant/panel.py` 的 `lazy_module("…")` 字面量，冻结包里靠这里才能进模块图
    # ——否则引擎一开、侧栏一列 Harness 会话就 `ModuleNotFoundError`（源码测试全绿）。
    "pet.assistant.harness_lane",
    "pet.assistant.harness_sessions",
    # ``pet/chat/__init__.py`` 的 PEP 562 表（``from pet.chat import ChatService``
    # 走 ``__getattr__`` ⇒ ``import_module(".service")``）。两者通常也被别处的静态
    # import 捎进图里，登记它们是为了"清单 = 源码里所有动态目标"这条判据不留豁口。
    "pet.chat.models",
    "pet.chat.service",
)


def repo_root() -> Path:
    """仓库根（本文件在 ``<root>/scripts/`` 下）。"""
    return Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- 清单 → 参数


def is_chat_variant(variant: str) -> bool:
    """chat 变体判据只有一条：名字带 ``-chat`` 后缀（与脚本的 NoChat 标记互证）。"""
    validate_variant(variant)
    return variant.endswith("-chat")


def validate_variant(variant: str) -> str:
    """未知变体直接报错：猜成 chat/no-chat 都会打出缺模块的包。"""
    if variant not in KNOWN_VARIANTS:
        raise ValueError(
            f"未知变体 {variant!r}（可用：{', '.join(KNOWN_VARIANTS)}）——"
            "新增变体要同时改三个构建脚本、变体表和本文件"
        )
    return variant


def _is_excluded(target: str) -> bool:
    return target.startswith(tuple(EXCLUDED_IN_NO_CHAT))


def targets_for(variant: str) -> tuple[str, ...]:
    """该变体必须带上的动态目标（chat 全带；no-chat 去掉被排除包里的）。"""
    if is_chat_variant(variant):
        return ALWAYS_TARGETS + CHAT_ONLY_TARGETS
    return tuple(t for t in ALWAYS_TARGETS + CHAT_ONLY_TARGETS if not _is_excluded(t))


def hidden_import_args(variant: str) -> tuple[str, ...]:
    """→ ``("--hidden-import", "pet.x", "--hidden-import", "pet.y", …)``。

    构建脚本按行读它、原样拼进 PyInstaller 的参数向量；**不允许**在脚本里再写一份
    模块名（那正是 Linux/macOS 缺 16 个目标的原因）。
    """
    args: list[str] = []
    for target in targets_for(variant):
        args.extend(("--hidden-import", target))
    return tuple(args)


# ---------------------------------------------------------------- 源码 → 清单


def module_name_of(path: Path, root: Path) -> str:
    """``<root>/pet/a/__init__.py`` → ``pet.a``；``<root>/pet/a/b.py`` → ``pet.a.b``。"""
    parts = list(path.relative_to(root).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _targets_in(path: Path, root: Path) -> set[str]:
    """一个源文件里的动态导入目标（AST 口径，见模块说明）。"""
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    # 便宜的预筛：两个判据都只认这两个**字面 token**（与下面的 AST 判据等价，不是另一套
    # 规则）。pet/ 有 385 个 .py，全量 AST 实测 2.4 s，预筛后 0.25 s——构建期自检与
    # 测试都要跑它，值得。
    if "lazy_module(" not in source and "_LAZY_ATTRS" not in source:
        return set()
    try:
        tree = ast.parse(source, filename=str(path))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    package = module_name_of(path, root)
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            # `lazy_module("pet.assistant.jobs")`（模块级字符串，运行期才 import）
            name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
            if name != "lazy_module" or not node.args:
                continue
            arg = node.args[0]
            if (isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                    and "." in arg.value):
                found.add(arg.value)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            # PEP 562：`_LAZY_ATTRS = {"名字": ".子模块"}` ⇒ `__getattr__` 里
            # `import_module(相对名, __name__)`，静态分析同样看不见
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
                found.add(package + relative if relative.startswith(".") else relative)
    return found


def scan_targets(pet_dir: Path | None = None) -> tuple[str, ...]:
    """扫 ``pet/**.py``，返回排序后的动态导入目标（清单的"源码侧"答案）。"""
    pet_dir = Path(pet_dir) if pet_dir is not None else repo_root() / "pet"
    root = pet_dir.parent
    targets: set[str] = set()
    for path in sorted(pet_dir.rglob("*.py")):
        targets |= _targets_in(path, root)
    return tuple(sorted(targets))


def declared_targets() -> tuple[str, ...]:
    return ALWAYS_TARGETS + CHAT_ONLY_TARGETS


def module_exists(target: str, root: Path | None = None) -> bool:
    """清单项在源码里真的是模块（``pet/a/b.py`` 或 ``pet/a/b/__init__.py``）。"""
    root = Path(root) if root is not None else repo_root()
    parts = target.split(".")
    base = root.joinpath(*parts)
    return base.with_suffix(".py").is_file() or (base / "__init__.py").is_file()


def problems(root: Path | None = None) -> list[str]:
    """清单与源码口径的自检项；空列表 = 可以打包。

    「三端脚本是不是真的从这里取参数」不在这里判——那是
    ``tests/test_onedir_lazy_imports.py`` 的事（构建期只需要知道清单本身没错）。
    """
    root = Path(root) if root is not None else repo_root()
    pet_dir = root / "pet"
    issues: list[str] = []

    declared = declared_targets()
    duplicates = sorted({name for name in declared if declared.count(name) > 1})
    if duplicates:
        issues.append(f"清单里有重复项：{', '.join(duplicates)}")

    missing = sorted(set(scan_targets(pet_dir)) - set(declared))
    if missing:
        issues.append(
            "源码里的动态导入目标没登记（冻结包会缺这些模块）："
            + ", ".join(missing)
        )

    unknown = sorted(name for name in declared if not module_exists(name, root))
    if unknown:
        issues.append("清单里的名字不是真实模块（拼错或搬家了）：" + ", ".join(unknown))

    stray = sorted(name for name in CHAT_ONLY_TARGETS if not _is_excluded(name))
    if stray:
        issues.append(
            "chat 专属目标不在 no-chat 变体排除的包里（该变体会缺它们）："
            + ", ".join(stray))
    return issues


# ---------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="三端共用的 PyInstaller 动态导入目标清单（--hidden-import 的唯一真相源）")
    parser.add_argument("--variant", default=None,
                        help=f"为某个变体输出参数（{', '.join(KNOWN_VARIANTS)}）")
    parser.add_argument("--check", action="store_true",
                        help="自检：清单是否覆盖源码里的全部动态目标")
    parser.add_argument("--list", action="store_true", help="打印清单")
    args = parser.parse_args(argv)

    if not (args.variant or args.check or args.list):
        parser.error("至少给一个：--variant / --check / --list")

    status = 0
    if args.check:
        issues = problems()
        if issues:
            status = 1
            sys.stderr.write(
                "FAIL: 动态导入目标清单与源码不一致——构建中止（缺 hidden-import 的包会"
                "在冻结后 ModuleNotFoundError，源码测试全绿）：\n  "
                + "\n  ".join(issues)
                + f"\n清单：{Path(__file__).resolve()}\n")
        else:
            print(f"OK: 动态导入目标清单覆盖源码（{len(declared_targets())} 项）")

    if args.list:
        for name in declared_targets():
            print(name)

    if args.variant:
        try:
            for item in hidden_import_args(args.variant):
                print(item)
        except ValueError as error:
            sys.stderr.write(f"FAIL: {error}\n")
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
