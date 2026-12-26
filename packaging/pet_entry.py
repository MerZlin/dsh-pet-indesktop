# -*- coding: utf-8 -*-
"""
PyInstaller 打包入口。

不能直接用 pet/__main__.py（其中的相对导入 `from .app import main`
在 PyInstaller 冻结模式下会解析失败，导致依赖收集为空）。

构建命令（项目根目录）：
    python -m PyInstaller --noconfirm --clean --onefile --windowed --noupx ^
        --name dsh-pet-standalone-webm ^
        --collect-all imageio_ffmpeg ^
        --add-data "assets/characters;assets/characters" ^
        packaging/pet_entry.py

注意：`--runtime-tmpdir "."` 是按“进程当前工作目录”解析的，不是 exe 所在目录。
因此开机自启（pet/autostart.py）会先用 `start /D` 切到 exe 目录再启动；直接双击
exe 时资源管理器默认工作目录就是 exe 所在目录，行为一致。
"""

import sys

# 同 pet/__main__：Qt 插件路径消毒必须最早（issue #323）
from pet.qt_plugin_sanitizer import sanitize_plugin_path as _sanitize_plugin_path

_sanitize_plugin_path()

from pet.startup_failure_log import install as _install_startup_failure_log

# 启动早期异常钩子（issue #411）：冻结入口是 pythonw 的 GUI 进程，没有 stderr、
# _setup_logging 之前 logging 也没有 handler，未捕获异常否则无处可查。装在分流之前
# （连 --uninstall-cleanup / --settings / --ocr-worker 的早期失败一并留痕）。只做
# 加法：正常启动不建文件、不改既有日志、退出语义不变。
_install_startup_failure_log()

from pet.runtime_cleanup import mark_frozen_runtime_dir

# onefile 运行目录的归属标记：本次启动标记自己，下一次启动才敢把这个目录当遗留
# 清理（没有本产品标记的 `_MEI*` 一律不删，见 pet/runtime_cleanup.py）。onedir
# 的 _MEIPASS 是安装目录里的 _internal，这里不会写任何东西。
mark_frozen_runtime_dir()

if "--uninstall-cleanup" in sys.argv:
    # 卸载清理同样必须在 import pet.app 之前分流：否则参数会当成普通启动
    #（拉起素材库/ffmpeg/托盘），清理根本不执行。入口只透传退出码。
    from pet.uninstall_cleanup import main as uninstall_cleanup_main

    sys.exit(uninstall_cleanup_main())

if "--settings" in sys.argv:
    # exe 自启动参数分流：设置页独立进程必须在 import pet.app 之前分流，否则子进程
    # 会把整个桌宠（素材库/ffmpeg/托盘/灵动岛）再拉一份，独立进程省内存的前提就没了。
    # 用绝对导入：pet/__main__.py 的相对导入在 PyInstaller 顶层入口会解析失败
    #（见本文件模块 docstring），但作为包内模块 import 进来时相对导入正常。
    from pet.__main__ import _run_settings

    sys.exit(_run_settings())

if "--ocr-worker" in sys.argv:
    # 本地 OCR 的识别子进程（切片 5）。冻结包里 exe 自己就是解释器，所以识别子进程
    # 是"本 exe 加一个内部子命令"，路由**必须**登记在这里——冻结启动走的是本文件，
    # pet/__main__.py 不参与。同样必须在 import pet.app 之前分流：这条路径要的正是
    # "别把 Qt / 素材库 / 托盘拖进来"。
    from pet.__main__ import _run_ocr_worker

    sys.exit(_run_ocr_worker())

if "--host-service" in sys.argv:
    # 宿主协助进程（W11-WEBBRIDGE）：Harness 的抓取式搜索经它回到产品里**同一份**
    # `pet/chat/web_search.py`。同一条理由必须在 import pet.app 之前分流——漏掉它的
    # 形态是静默的：exe 收下 `--host-service` 当无名参数忽略、照常拉起一只完整桌宠并
    # 永久驻留，而宿主桥那条链永远等不到答复（于是默认引擎的搜索又变成"没有工具"）。
    # 守卫：tests/test_host_services_bridge.py::test_the_frozen_entry_routes_host_service_*。
    from pet.assistant.host_services import main as host_service_main

    sys.exit(host_service_main(sys.argv[1:]))

if "--document-worker" in sys.argv:
    # 文档 worker（W14-D3）：Harness 的 PDF 长解析经它回到产品里**同一份** QtPdf 渲染与
    # 随包 OCR。同样必须在 import pet.app 之前分流（漏掉就是静默拉起一只完整桌宠）。
    # 守卫：tests/test_document_worker.py::test_the_frozen_entry_routes_document_worker。
    from pet.document_worker import main as document_worker_main

    sys.exit(document_worker_main(sys.argv[1:]))

# headless 助手（`--agent "<任务>" [--workspace DIR] [--harness …]`）与旧数据迁移
# （`--harness-migrate [--apply] [--source DIR] [--bundle DIR]`）共用
# `pet.agent_headless.main` 的分流：同一份参数解析、JSON Lines 口径与退出码。判据与
# `pet/__main__._main()` 逐字一致：只在参数里真的出现 `--agent` / `--agent=…` /
# `--harness-migrate` 时进入，任务正文里出现的 `--settings` 之类不会被误判。**这条同样
# 必须在这里分流**：冻结启动走的是本文件，`pet/__main__.py` 不参与。漏掉它的形态是
# 静默的——exe 收下任务正文、当无名参数忽略、照常拉起一只完整桌宠（2026-11-13 D4 打包
# 实测），于是"用最终产物跑核心任务"根本没有发生，而进程退出码看起来还正常；
# `--harness-migrate` 漏掉同样静默：`_MIGRATE_USAGE` 声明可用的那条命令一次也跑不到
# 迁移，反而拉起一只桌宠并驻留。
# 守卫：tests/test_agent_headless.py::test_frozen_entry_routes_agent_before_importing_app
# 与 test_frozen_entries_dispatch_the_same_early_flags。
if (
    any(arg == "--agent" or str(arg).startswith("--agent=") for arg in sys.argv[1:])
    or "--harness-migrate" in sys.argv[1:]
):
    from pet.agent_headless import main as agent_headless_main

    sys.exit(agent_headless_main(sys.argv[1:]))

from pet.app import main

if __name__ == "__main__":
    sys.exit(main())