# -*- coding: utf-8 -*-
"""PyInstaller entry for the desktop-pet build without the AI chat feature."""
import json
import sys

# Same as pet_entry: Qt plugin path sanitising has to run before any PySide6 import
# (issue #323). Without it an inherited QT_PLUGIN_PATH / QT_QPA_PLATFORM_PLUGIN_PATH
# can make Qt load a foreign platform plugin and fail to start.
from pet.qt_plugin_sanitizer import sanitize_plugin_path as _sanitize_plugin_path

_sanitize_plugin_path()

from pet.startup_failure_log import install as _install_startup_failure_log

# 启动早期异常钩子（issue #411）：同 pet_entry.py——冻结入口是 pythonw 的 GUI 进程，
# 没有 stderr，_setup_logging 之前的未捕获异常否则无处可查。只做加法。
_install_startup_failure_log()

from pet.runtime_cleanup import mark_frozen_runtime_dir

# 同 pet_entry.py：onefile 运行目录归属标记 + 卸载清理分流都必须在
# import pet.app 之前完成（否则清理参数会当成普通启动，清理不执行）。
mark_frozen_runtime_dir()


def _refuse_in_variant(code, message):
    """本变体没有这项能力：一行 JSON + 配置错退出码（2），**不落回桌宠**。

    冻结的 `--windowed` 产物可能根本没有 std 句柄（`sys.stdout` 为 `None`）：能写就写，
    写不了也不能因为这条诊断再抛一次异常。消费方按 `code` 分支——"这个变体没有这项
    能力"与"任务自己失败"必须能分开，所以两条拒绝各带一个闭集码。
    """
    event = json.dumps(
        {"type": "error", "turn_id": "", "code": code, "message": message,
         "exit_code": 2},
        ensure_ascii=False)
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None:
            try:
                stream.write(event + "\n")
                stream.flush()
            except (OSError, ValueError):
                pass


if "--uninstall-cleanup" in sys.argv:
    from pet.uninstall_cleanup import main as uninstall_cleanup_main

    sys.exit(uninstall_cleanup_main())

if "--settings" in sys.argv:
    # 同 pet_entry.py：--settings 必须在 import pet.app 之前分流到独立设置进程。
    # no-chat 变体里 pet.chat 被 excludes 剔除，_run_settings 经冻结模块表探测到
    # 「没有这个真实模块」（只剩 --add-data 目录的命名空间包不算）并传
    # include_ai=False（不构造 AI 设置页）。
    from pet.__main__ import _run_settings

    sys.exit(_run_settings())

if "--ocr-worker" in sys.argv:
    # 同 pet_entry.py：本地 OCR 的识别子进程，必须在 import pet.app 之前分流。
    from pet.__main__ import _run_ocr_worker

    sys.exit(_run_ocr_worker())

if "--document-worker" in sys.argv:
    # 文档 worker（W14-D3）。本变体没有助手，但这条分流仍要接住：不接住的话 exe 会把
    # 这个参数当无名参数忽略、拉起一只桌宠，父进程那条解析永远等不到答复。
    from pet.document_worker import main as document_worker_main

    sys.exit(document_worker_main(sys.argv[1:]))

# 旧数据迁移（`--harness-migrate [--apply] [--source DIR] [--bundle DIR]`）。迁移器与
# 导入器都在 `pet.assistant`（本变体整包排除，见 scripts/build_onedir.ps1 的 $excludes），
# 这条命令在这里跑不起来——但**必须**在 import pet.app 之前接住：不接住的话 exe 把这个
# 参数当无名参数忽略、拉起一只桌宠并驻留，`_MIGRATE_USAGE` 声明可用的那条命令既没有
# JSON 也没有退出码，与 `--agent` 漏分流是同一个 bug。
# 这里**不打印用法**：那段用法承诺的是"建束 → 校验 → 导入"，本变体一步也走不到，印出来
# 就是承诺做不到的事；拒绝行里写明去看用法的地方（带 chat 的变体）。
# 守卫：tests/test_agent_headless.py::test_frozen_entries_dispatch_the_same_early_flags。
if "--harness-migrate" in sys.argv[1:]:
    _refuse_in_variant(
        "migration_unavailable_in_variant",
        "no-chat 变体不含迁移器（pet.assistant 已排除），--harness-migrate 不可用；"
        "请使用带 chat 的变体（python -m pet --harness-migrate -h 看用法）")
    sys.exit(2)

# headless 助手（`--agent "<任务>" [--workspace DIR] [--harness …]`）。本变体把
# `pet.chat` / `pet.assistant` 整包排除（见 scripts/build_onedir.ps1 的 $excludes），
# 助手那条链在这里跑不起来——但**必须**在 import pet.app 之前分流：不接住的话 exe
# 会把任务正文当无名参数忽略、照常拉起一只完整桌宠并永久驻留，调用方既没有 JSON
# 也没有退出码（2026-11-13 D4 打包实测：`--agent --json` 22 秒后仍在 GUI 事件循环）。
# 诚实失败：一行 JSON + 配置错退出码（与 agent_headless 的 EXIT_CONFIG 同一语义），
# 消费方按 `code` 就能区分"这个变体没有这项能力"和"任务自己失败"。
# 守卫：tests/test_agent_headless.py::test_frozen_no_chat_entry_refuses_agent_instead_of_starting_the_pet。
if any(arg == "--agent" or str(arg).startswith("--agent=") for arg in sys.argv[1:]):
    _refuse_in_variant(
        "agent_unavailable_in_variant",
        "no-chat 变体不含助手能力（pet.chat / pet.assistant 已排除），"
        "--agent 不可用；请使用带 chat 的变体")
    sys.exit(2)

from pet.app import main

if __name__ == "__main__":
    sys.exit(main(enable_chat=False))
