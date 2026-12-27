# -*- coding: utf-8 -*-
"""python -m pet 入口。"""

import sys

# Qt 插件路径消毒必须早于任何 PySide6 导入（issue #323：外部 QT_PLUGIN_PATH
# 会把旧版本插件 DLL 排在本应用自带插件之前，跨版本 ABI 冲突）
from .qt_plugin_sanitizer import sanitize_plugin_path as _sanitize_plugin_path
# 启动早期异常钩子（issue #411 第 ① 项）：零依赖、只在真出异常时写盘。
from .startup_failure_log import install as _install_startup_failure_log

_sanitize_plugin_path()


def _chat_available() -> bool:
    """打包变体是否带 AI 聊天（no-chat 变体 excludes=['pet.chat']）。

    只做查表探测，不 import pet.chat——设置进程启动不该白付聊天模块的导入成本。

    「``find_spec`` 不是 None」不足以回答这个问题：no-chat 产物里 ``--add-data``
    会把 ``pet/chat/`` 目录建出来，``pet/chat/__init__.py`` 却不在 PYZ 里，查到的
    于是是 **PEP 420 命名空间包**（``origin``/``loader`` 都为空壳）。按它判「有
    chat」会让设置进程带着 ``include_ai=True`` 去构造 AI 设置页，而那个模块根本
    不存在。真实存在的判据只有一条，与冻结产物里的声明入口检查共用同一个定义
    （``module_manifest.module_present``）。
    """
    from .module_manifest import module_present

    return module_present("pet.chat")


def _assistant_available() -> bool:
    """打包变体是否带肥鱼助手（no-chat 变体把 ``pet.assistant`` 一起排掉）。

    判据与 :func:`_chat_available` 完全同源（``module_manifest.module_present``），
    **不能**用"目录在不在"代替：``--add-data`` 会把 ``pet/assistant/`` 建出来并留下
    一份 ``module.toml``，按目录判会把命名空间包当成真模块。

    助手硬依赖 chat 的工具内核（provider / 工具循环 / 确认卡 / 审计），所以两个包
    必须同时存在——构建期对账放在这里，运行期由 ``open_panel`` 各自早退。
    """
    from .module_manifest import module_present

    return module_present("pet.assistant") and module_present("pet.chat")


def _exec_settings(app, config, *, include_ai: bool = True, initial_page: str = "",
                   chat_build_capable: bool | None = None) -> int:
    """独立设置进程主体：锁 + 独立对话框 + 事件循环。

    单独拆一层是为了让测试能注入最小 QApplication/临时 Config，不必真的跑
    一个阻塞的 app.exec() 或用真实用户配置目录。
    """
    import logging

    from PySide6.QtCore import QLockFile, Qt

    # 单实例：设置进程自己持有 settings.lock 直到退出（QLockFile 在解锁/析构时
    # 删除锁文件；崩溃残留的锁由 QLockFile 按 pid 存活判定为陈旧后接管）。
    # 主进程经同一把锁判断"是否已有设置页开着"，已持有则不再拉起。
    lock = QLockFile(str(config.dir / "settings.lock"))
    lock.setStaleLockTime(30000)
    if not lock.tryLock(0):
        logging.getLogger(__name__).info("已有设置进程持有 settings.lock，本次退出")
        return 0
    from .modern_settings_dialog import ModernSettingsDialog

    # parent=None + standalone=True：没有桌宠窗口可依附，试听/避让由
    # pet.settings_standalone 提供进程内最小宿主。
    dialog_kwargs = {"include_ai": include_ai, "standalone": True,
                     "chat_build_capable": chat_build_capable}
    if initial_page:
        dialog_kwargs["initial_page"] = initial_page
    dialog = ModernSettingsDialog(config, parent=None, **dialog_kwargs)
    # finished owns shutdown. Avoid a second Quit queued by last-window close.
    dialog.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
    dialog.finished.connect(lambda _result: app.quit())
    dialog.show()
    # Accessory 设置进程（macOS 无 Dock 图标、不进 Cmd-Tab）被盖住后没有任何
    # 找回手段——show 后主动置前（三平台安全；进程内路径 app.py 本就有这两句，
    # PR #333 审查 M1）
    dialog.raise_()
    dialog.activateWindow()
    try:
        return app.exec()
    finally:
        lock.unlock()


def _settings_instance_id(argv) -> str:
    """从 --settings 附加参数里取 instance_id（缺省空 = 主宠，按 slot0 分流，#271）。

    进程内多窗时第二窗的 config 是
    config-slot-N.json，而进程级 DSH_PET_INSTANCE 仍是主窗的；主进程会显式
    追加 --instance slot-N 把子进程指到正确的那份配置。
    """
    try:
        index = argv.index("--instance")
    except ValueError:
        return ""
    if index + 1 >= len(argv):
        return ""
    return str(argv[index + 1] or "").strip()


def _settings_page(argv) -> str:
    try:
        index = argv.index("--settings-page")
    except ValueError:
        return ""
    if index + 1 >= len(argv):
        return ""
    return str(argv[index + 1] or "").strip()


def _run_settings(config=None) -> int:
    """--settings：设置页独立进程（不导入 pet.app）。

    参照 --uninstall-cleanup 的免 GUI 分流范式，但设置页自身要 GUI：只拉起最小
    QApplication + Config + ModernSettingsDialog。**严禁**导入 pet.app——那会连带
    载入素材库/ffmpeg/托盘/灵动岛，独立进程省内存的前提（也省启动时间）就没了。
    """
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)
    # 子菜单交互参数（sloppy close / 展开等待 / 滚动）在 QMenu **构造时**缓存，
    # 建完菜单再 setStyle 无效 —— 必须在建任何菜单之前装到 QApplication 上。
    from .context_menus.menu_styles.common import install_responsive_menu_style

    install_responsive_menu_style(app)
    from .platform_mac import _mac_set_dock_icon_visible

    # The main pet owns the Dock item; its settings helper remains a GUI accessory.
    _mac_set_dock_icon_visible(False)
    # 设置进程只有设置窗一个窗口：关窗即退出，OS 立刻回收全部内存
    #（进程内设置页首开留下的字体/样式/模块高水位没有卸载 API，只能靠进程退出）。
    app.setQuitOnLastWindowClosed(True)
    # 图片解码上限：设置页要用 QImageReader 读用户挑的头像/图片文件，超大图在
    # Qt 默认上限（256 MB/张，本机实测）下读不出来。与 pet/app.py::main 同一处设定
    # （这里的 QApplication 是本进程自己建的，静态设置不跨进程继承）。
    from .qt_image_limits import apply_image_allocation_limit
    apply_image_allocation_limit()
    if config is None:
        from .config import Config

        # DSH_PET_INSTANCE 由主进程经环境继承下来：子肥鱼的设置进程编辑的是
        # 它自己的 config-slot-N.json，与主进程同一份文件；多窗场景由主进程
        # 追加 --instance 显式指明。
        config = Config(instance_id=_settings_instance_id(sys.argv))
    # 功能模块激活：设置进程按盘上「下次启动」集合冻结快照——设置 UI 反映
    # 待生效状态；不做迁移判定（那是主进程启动的职责）。config 无论是本进程
    # 新建还是调用方传入都要冻结（含 is_active 的使用点在分支外）。
    from . import feature_activation as _feature_activation

    _feature_activation.freeze_for_settings_process(config)
    try:
        config.dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return _exec_settings(
        app, config, include_ai=_chat_available() and _feature_activation.is_active("chat"),
        initial_page=_settings_page(sys.argv),
        chat_build_capable=_chat_available(),
    )


def _run_ocr_worker() -> int:
    """--ocr-worker：本地 OCR 的识别子进程（**不导入 pet.app，也不导入 PySide**）。

    切片 5 把识别搬进独立进程，为的是"用完就丢"里的内存**真归零**——进程退出时
    操作系统把所有 native 堆都收走。这条路径唯一的存在理由是省：它只该付
    rapidocr / numpy / onnxruntime 的导入成本，多拖一个 Qt（实测约 0.2 s）就等于
    每次识屏白加一段等待，所以路由必须在 ``from .app import main`` **之前**分流
    （与 ``--settings`` / ``--uninstall-cleanup`` 同一范式），且 ocr_worker 自己
    只 import 标准库。

    冻结态下这条路由同样登记在 ``packaging/pet_entry.py``：那份入口才是 exe 的
    ``__main__``，``pet/__main__.py`` 在冻结包里根本不参与启动。
    """
    from .screen_capture.ocr_worker import main as ocr_worker_main

    return ocr_worker_main()


def _main() -> int:
    # headless 助手与旧数据迁移共用 agent_headless.main 的分流：同一份参数解析、
    # JSON Lines 口径与退出码，且都不导入 pet.app、不建 QApplication——在 Qt 分流
    # 之前接住。`--agent` 只在参数里真的出现时进入，任务正文里的 "--settings" 之类
    # 不会被误判。`--harness-migrate` 同样必须在这里接住：漏掉它的形态与
    # `--document-worker` 一样是静默的——参数被当无名参数忽略、拉起一只完整桌宠，
    # 而 `agent_headless._MIGRATE_USAGE` 声明可用的那条命令一次也跑不到迁移。
    # 两者互斥（不是"先到先得"）的判定放在 agent_headless.main 一处，入口不复刻。
    if (
        any(arg == "--agent" or str(arg).startswith("--agent=") for arg in sys.argv[1:])
        or "--harness-migrate" in sys.argv[1:]
    ):
        from .agent_headless import main as agent_headless_main
        return agent_headless_main(sys.argv[1:])
    # 卸载清理走无 GUI 路径：不导入 pet.app（避免拉起 QApplication/事件循环），
    # 并与两个冻结入口共用 pet.uninstall_cleanup.main——逐步诊断输出、配置目录留痕、
    # 退出码语义只有那一处实现，入口侧不再自己复刻一份。
    if "--uninstall-cleanup" in sys.argv:
        from .uninstall_cleanup import main as uninstall_cleanup_main
        return uninstall_cleanup_main()
    # 设置页独立进程同样不导入 pet.app（模块集合是主进程的子集，见模块 docstring）。
    if "--settings" in sys.argv:
        return _run_settings()
    # OCR 识别子进程：同样不导入 pet.app，而且**连 Qt 都不导入**（见 _run_ocr_worker）。
    if "--ocr-worker" in sys.argv:
        return _run_ocr_worker()
    # 宿主协助进程（W11-WEBBRIDGE）：Harness 的抓取式搜索经它执行。同一条理由——
    # 这条路径要的正是"别把 Qt / 素材库 / 托盘拖进来"，而且必须在 import pet.app 之前分流。
    if "--host-service" in sys.argv:
        from .assistant.host_services import main as host_service_main
        return host_service_main(sys.argv[1:])
    # 文档 worker（W14-D3）：Harness 的 PDF 长解析经它执行（QtPdf 渲染 + 随包 OCR）。
    # 同一条理由必须在 import pet.app 之前分流——漏掉它的形态是静默的：exe 把
    # `--document-worker` 当无名参数忽略、拉起一只完整桌宠并永久驻留，而父进程那条
    # 解析永远等不到答复（于是扫描件又变回"没有文字层"）。
    if "--document-worker" in sys.argv:
        from .document_worker import main as document_worker_main
        return document_worker_main(sys.argv[1:])
    from .app import main as app_main
    return app_main()


if __name__ == "__main__":
    # 启动早期异常钩子（issue #411 第 ① 项）：``_setup_logging`` 之前的未捕获异常
    # 在 pythonw 产物里既不上屏也不落盘，用户视角只有"双击没反应"。**只在这个分支
    # 安装**：``_main()`` 会被测试（以及任何 in-process 调用方）直接调用，装在函数里
    # 等于把整个宿主进程的解释器级异常上报换成"写盘 + 链回原钩子"。模块级更不行
    # ——本模块被设置进程与大量测试 import。以入口身份运行时，这里就是最早的时机。
    # 只做加法：正常启动不建文件、不改既有日志、退出语义不变。
    _install_startup_failure_log()
    sys.exit(_main())
