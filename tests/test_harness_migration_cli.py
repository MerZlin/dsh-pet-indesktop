# -*- coding: utf-8 -*-
"""`python -m pet --harness-migrate` 这条 CLI 必须真的走到迁移入口。

三件事分开盯，因为它们的失效形态不同：

1. **分流**：`pet.__main__._main()` 必须在 `from .app import main` **之前**认出
   `--harness-migrate`。漏掉它的形态是静默的——参数被当无名参数忽略、拉起一只完整
   桌宠并驻留，`agent_headless._MIGRATE_USAGE` 宣告可用的那条命令一次也跑不到迁移，
   调用方既拿不到 JSON Lines 也拿不到退出码（与 2026-11-13 D4 的 `--agent` 同型）。
2. **同一份实现**：参数校验、帮助文本、退出码都来自 `run_harness_migration`
   （0 成功 / 1 失败 / 2 参数错）。失败同样以 `migration_done(ok=false)` 收尾——
   包括迁移器自己的 `MigrationError`，不许只落一行 `code:"migration"` 的 error
   （那个形状读起来像"这一轮还没结束"）。
3. **组合拒绝**：`--agent` 与 `--harness-migrate` 是两种模式，同时给出必须**明确
   拒绝**（退出码 2 + 一行原因），既不落进 GUI，也不"挑一个跑"。

全部走子进程（`python -m pet …`）：进程内直接调 `_main()` 证明不了"没有导入
pet.app"，而 GUI 泄漏的判据恰恰是**导入与滞留**两个动作。子进程用隔离的
HOME/APPDATA/USERPROFILE，并用 `sitecustomize` 拦住 PySide6 与 `pet.app` 的导入
尝试，把"没碰 Qt、没碰 GUI"变成标记文件上的断言。

打包产物真正执行的是 `packaging/pet_entry*.py`，**不是** `python -m pet`：这两个文件
也各有一条真子进程用例（chat 入口跑同一条迁移路径、no-chat 入口跑拒绝），判据同样是
JSON Lines + 退出码 + 导入闸。

迁移的默认模式是干跑：不调模型、不起 pet-harness，所以本文件不需要任何 provider
凭据，也不需要 Rust 二进制。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

#: 子进程的导入闸。名字从环境变量读，所以同一份代码既能只拦 PySide6，也能连
#: `pet.app` 一起拦（见 `_run_cli(..., blocked=...)`）。每次**尝试**都写一行标记，
#: 这样"没导入"是证出来的，而不是"没报错所以大概没导入"。
_SITE_CUSTOMIZE = '''\
import os
import sys

_marker = os.environ.get("A12_BLOCK_MARKER")
_blocked = tuple(name for name in os.environ.get("A12_BLOCK_NAMES", "").split(",") if name)


class _Blocker:
    def find_spec(self, fullname, path=None, target=None):
        for name in _blocked:
            if fullname == name or fullname.startswith(name + "."):
                if _marker:
                    with open(_marker, "a", encoding="utf-8") as handle:
                        handle.write(fullname + "\\n")
                raise ImportError(fullname + " is blocked by the harness-migration CLI test")
        return None


sys.meta_path.insert(0, _Blocker())
'''


def _cli_environment(tmp_path: Path, blocked) -> tuple:
    """→ (env, marker)。隔离家目录；顺带把 provider 凭据变量清干净。"""
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    block_dir = tmp_path / "import-block"
    block_dir.mkdir(exist_ok=True)
    marker = tmp_path / "blocked-imports.txt"
    (block_dir / "sitecustomize.py").write_text(_SITE_CUSTOMIZE, encoding="utf-8")
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["APPDATA"] = str(home)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = os.pathsep.join([str(block_dir), str(REPO_ROOT)])
    env["A12_BLOCK_NAMES"] = ",".join(blocked)
    env["A12_BLOCK_MARKER"] = str(marker)
    # 迁移路径本来就不调模型；清掉凭据/端点是为了让"这条命令绝不会联网调 provider"
    # 变成环境事实，而不是靠读代码得出的判断。
    for key in ("QT_QPA_PLATFORM", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH",
                "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY", "DSH_HOME", "PET_HARNESS_BIN"):
        env.pop(key, None)
    return env, marker


def _run_cli(tmp_path: Path, *args, blocked=("PySide6",)):
    env, marker = _cli_environment(tmp_path, blocked)
    completed = subprocess.run(
        [sys.executable, "-m", "pet", *args],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    return completed, marker


def _run_entry(tmp_path: Path, entry: str, *args, blocked=("PySide6", "pet.app")):
    """真跑 `packaging/<entry>` 这个**文件**：打包产物的 `__main__` 就是它。

    与 `_run_cli` 的差别只在启动方式（脚本 vs `-m pet`）；隔离环境与导入闸是同一份，
    所以两条路径的"没碰 Qt/没碰 GUI"可以逐字对比。
    """
    env, marker = _cli_environment(tmp_path, blocked)
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "packaging" / entry), *args],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120,
    )
    return completed, marker


def _json_lines(completed) -> list:
    return [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]


def _assert_no_blocked_import(marker: Path) -> None:
    attempted = marker.read_text(encoding="utf-8") if marker.exists() else ""
    assert attempted.strip() == "", f"这条命令碰了被禁的导入：{attempted}"


# ------------------------------------------------------------------ 帮助与参数校验
def test_module_entry_help_prints_the_migration_usage(tmp_path) -> None:
    """`-h` 走到迁移入口自己那段用法，而不是启动桌宠。

    冻结尾盘的路由漏一条时，`--harness-migrate -h` 的形态是**拉起 GUI 并驻留**
    （D4 的 `--agent --json` 实测 22 秒仍在事件循环），所以这里用超时兜底：真掉进
    GUI，子进程会挂到超时，用例红。
    """
    completed, marker = _run_cli(tmp_path, "--harness-migrate", "--help",
                                 blocked=("PySide6", "pet.app"))
    assert completed.returncode == 0, (completed.stdout, completed.stderr)
    assert completed.stdout.startswith("用法: python -m pet --harness-migrate")
    assert "不能与 --agent 组合" in completed.stdout, "帮助要写清两种模式不能组合"
    _assert_no_blocked_import(marker)


def test_module_entry_refuses_an_unknown_parameter_like_the_public_function(tmp_path) -> None:
    """退出码 2 + `error: 未知参数 …`：与 `run_harness_migration` 的参数错同一口径。"""
    completed, marker = _run_cli(tmp_path, "--harness-migrate", "--apply-now",
                                 blocked=("PySide6", "pet.app"))
    assert completed.returncode == 2, (completed.stdout, completed.stderr)
    assert "未知参数 --apply-now" in completed.stderr
    assert completed.stdout.strip() == "", "参数错不许输出半截 JSON Lines"
    _assert_no_blocked_import(marker)


def test_module_entry_refuses_a_directory_flag_without_a_value(tmp_path) -> None:
    completed, marker = _run_cli(tmp_path, "--harness-migrate", "--source",
                                 blocked=("PySide6", "pet.app"))
    assert completed.returncode == 2, (completed.stdout, completed.stderr)
    assert "--source 缺少参数" in completed.stderr
    assert completed.stdout.strip() == ""
    _assert_no_blocked_import(marker)


# ---------------------------------------------------------------------- 真迁移入口
def test_module_entry_dry_run_emits_migration_json_lines(tmp_path) -> None:
    """默认干跑：JSON Lines 三件齐、参数真的被收下、束目录一个字节都不建。

    `source` / `bundle` 出自 `migration_started` 而不是我们自己拼的字符串——只有
    真进了解析器并原样回显，才证明参数没在入口被吞掉。干跑不写盘这条来自迁移器
    自己的契约（`harness_migration.plan` = `build(dry_run=True)`）。
    """
    source = tmp_path / "legacy" / "assistant"
    source.mkdir(parents=True)
    bundle = tmp_path / "bundle"
    completed, marker = _run_cli(
        tmp_path, "--harness-migrate", "--source", str(source), "--bundle", str(bundle))
    assert completed.returncode == 0, (completed.stdout, completed.stderr)

    events = _json_lines(completed)
    assert events, f"没有 JSON Lines，实际 stdout：{completed.stdout!r}"
    started = events[0]
    assert started["type"] == "migration_started"
    assert started["apply"] is False
    assert started["source"] == str(source)
    assert started["bundle"] == str(bundle)
    steps = [event["step"] for event in events if event["type"] == "migration_step"]
    assert steps == ["plan"], f"干跑只该走 plan 一步，实际：{steps}"
    done = events[-1]
    assert done["type"] == "migration_done"
    assert done["ok"] is True and done["applied"] is False
    assert not bundle.exists(), "干跑不许在盘上建束目录"
    _assert_no_blocked_import(marker)


def test_module_entry_reports_a_missing_source_with_exit_one(tmp_path) -> None:
    """旧数据目录不存在是**失败**（退出码 1），不是参数错，也不是"成功迁移 0 条"。"""
    completed, _ = _run_cli(
        tmp_path, "--harness-migrate",
        "--source", str(tmp_path / "nowhere" / "assistant"),
        "--bundle", str(tmp_path / "bundle"))
    assert completed.returncode == 1, (completed.stdout, completed.stderr)
    events = _json_lines(completed)
    done = events[-1]
    assert done["type"] == "migration_done" and done["ok"] is False
    assert "旧数据目录不存在" in completed.stderr


def test_module_entry_reports_a_migration_error_as_migration_done(tmp_path) -> None:
    """迁移器自己的 `MigrationError` 也必须收口成 `migration_done(ok=false)` + 退出码 1。

    这条钉的是**事件收尾**，不是退出码：旧行为里 `source_not_namespace` 穿到 `main`
    的通用兜底，落成一行 `code:"migration"` 的 error 加 `turn_finished`，**没有
    `migration_done`**——按"每轮以 `migration_done` 收尾"读 JSON Lines 的消费方会以为
    这一轮还在跑。目录存在但名字不是助手命名空间，正好只经过 `harness_migration`
    这一层（不碰 pet-harness 二进制、不碰网络）。
    """
    source = tmp_path / "legacy" / "wrong_name"
    source.mkdir(parents=True)
    bundle = tmp_path / "bundle"
    completed, marker = _run_cli(
        tmp_path, "--harness-migrate", "--source", str(source), "--bundle", str(bundle),
        blocked=("PySide6", "pet.app"))
    assert completed.returncode == 1, (completed.stdout, completed.stderr)
    events = _json_lines(completed)
    done = events[-1]
    assert done["type"] == "migration_done", f"失败也必须以 migration_done 收尾：{events}"
    assert done["ok"] is False and done["applied"] is False
    assert done["code"] == "source_not_namespace", done
    assert done["sourceRoot"] == str(source), "失败事件要回显解析后的源目录"
    assert done["steps"] == [], "plan 没走完，不许报出不存在的步骤"
    assert "不是助手命名空间" in completed.stderr
    assert not bundle.exists(), "参数层面的失败一个字节都不许写"
    _assert_no_blocked_import(marker)


# ---------------------------------------------------------------- `--agent` 组合拒绝
@pytest.mark.parametrize("argv", (
    ("--agent", "整理这份报告", "--harness-migrate", "--apply"),
    ("--agent=整理这份报告", "--harness-migrate", "--apply"),
    ("--harness-migrate", "--agent", "整理这份报告", "--apply"),
))
def test_module_entry_refuses_agent_and_migrate_together(tmp_path, argv) -> None:
    """两种模式互斥：明确拒绝（退出码 2 + 一行原因），不落进 GUI，也不挑一个跑。

    旧行为是"悄悄挑一个"：`--agent` 先被 `pet/__main__` 分流走，`--harness-migrate`
    被 `agent_headless.main` 从 argv 里剔掉，剩下的 `--agent` 一路传到迁移解析器，
    报成"未知参数 --agent"——读起来像拼错，而真实原因是两个模式不能组合。这里
    同时钉住"拒绝"和"什么都没跑"（束目录不存在、stdout 无 JSON Lines）。
    """
    bundle = tmp_path / "bundle"
    completed, marker = _run_cli(
        tmp_path, *argv, "--source", str(tmp_path / "legacy" / "assistant"),
        "--bundle", str(bundle), blocked=("PySide6", "pet.app"))
    assert completed.returncode == 2, (completed.stdout, completed.stderr)
    assert "--harness-migrate 不能与 --agent" in completed.stderr
    assert completed.stdout.strip() == "", "拒绝时不许输出半截迁移事实"
    assert not bundle.exists(), "拒绝时一个迁移步骤都不许跑"
    _assert_no_blocked_import(marker)


# ------------------------------------------------------------ 冻结入口（打包产物路径）
@pytest.mark.parametrize("case, expected_code", (
    ("wrong_name", "source_not_namespace"),
    ("bundle_inside_source", "out_inside_source"),
))
def test_frozen_entry_reports_a_migration_error_as_migration_done(
        tmp_path, case, expected_code) -> None:
    """`MigrationError` 在**打包入口**这条路径上同样以 `migration_done(ok=false)` 收尾。

    `python -m pet` 已经有一条同名用例，但打包产物不走 `pet/__main__.py`，它走
    `packaging/pet_entry.py`（PyInstaller 的入口脚本）。两条路径共用
    `agent_headless.main`——"共用"这件事只有两边都真跑才成立：入口那层多一句
    `sys.exit(...)`、少一个 argv 切片，事件形状就会变，而 `-m pet` 那条照样绿。

    两种闭集码都过一遍，钉的是**透传**：`code` 取自 `MigrationError.code`，不是某一条
    硬编码；两种错都在 `harness_migration` 这一层抛（不碰 pet-harness 二进制、不碰网络），
    且都在 `plan` 的进度上报之前——所以 `steps` 必须是空的，不能报出没走过的步骤。
    第二种把束指到源树里（`source/bundle`），走的正是 `_refuse_unsafe_target` 那条。
    """
    source = tmp_path / "legacy" / ("wrong_name" if case == "wrong_name" else "assistant")
    source.mkdir(parents=True)
    bundle = source / "bundle" if case == "bundle_inside_source" else tmp_path / "bundle"
    completed, marker = _run_entry(
        tmp_path, "pet_entry.py", "--harness-migrate",
        "--source", str(source), "--bundle", str(bundle))
    assert completed.returncode == 1, (completed.stdout, completed.stderr)
    events = _json_lines(completed)
    done = events[-1]
    assert done["type"] == "migration_done", f"失败也必须以 migration_done 收尾：{events}"
    assert done["ok"] is False and done["applied"] is False
    assert done["code"] == expected_code, done
    assert done["sourceRoot"] == str(source), "失败事件要回显解析后的源目录"
    assert done["bundleDir"] == str(bundle), "失败事件要回显解析后的束目录"
    assert done["steps"] == [], "plan 没走完，不许报出不存在的步骤"
    assert not bundle.exists(), "参数层面的失败一个字节都不许写"
    _assert_no_blocked_import(marker)


@pytest.mark.parametrize("shape", ("bare", "apply", "help"))
def test_frozen_no_chat_entry_refuses_harness_migrate_in_a_real_process(tmp_path, shape) -> None:
    """no-chat 入口真子进程：一行 JSON + 退出码 2，**在 import pet.app 之前**。

    这个变体把 `pet.assistant` 整包排除，迁移器与导入器都在那儿——`--harness-migrate`
    没有任何实现可跑，所以必须显式拒绝，而不是"没看见这条参数"（那等于把参数当无名
    参数吞掉、拉起一只桌宠并驻留）。

    判据是导入闸：`pet.app` 与 PySide6 都拦住，拒绝行照样打出来、标记文件必须是空的
    ——"没碰 GUI"是证出来的，不是"没报错所以大概没碰"。另外钉住三条边界：束目录不建
    （一个迁移步骤都没跑）、`code` 是闭集码（消费方按它区分"变体没这项能力"与"任务
    自己失败"）、`-h` 同样拒绝且**不印用法**（那段用法承诺"建束 → 校验 → 导入"，
    本变体一步也走不到）。
    """
    source = tmp_path / "legacy" / "assistant"
    source.mkdir(parents=True)
    bundle = tmp_path / "bundle"
    tail = {"bare": (), "apply": ("--apply",), "help": ("-h",)}[shape]
    completed, marker = _run_entry(
        tmp_path, "pet_entry_no_chat.py", "--harness-migrate",
        "--source", str(source), "--bundle", str(bundle), *tail)
    assert completed.returncode == 2, (completed.stdout, completed.stderr)
    events = _json_lines(completed)
    assert [event["type"] for event in events] == ["error"], events
    assert events[0]["code"] == "migration_unavailable_in_variant", events[0]
    assert events[0]["exit_code"] == 2, events[0]
    assert "用法:" not in completed.stdout, "本变体不印自己做不到的用法"
    assert not bundle.exists(), "拒绝时一个迁移步骤都不许跑"
    _assert_no_blocked_import(marker)
