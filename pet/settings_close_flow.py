# -*- coding: utf-8 -*-
"""设置窗关闭前的保存闸门：失败不再是"关不掉"的死路，代次冲突也不再冒充写盘失败。

问题（2026-10-10 实机 ``.scratch/product-approved-gui-20261010/REPORT.md`` §4）：设置窗
开着的时候这只宠被托盘退出又重新生成（slot 代次 1 → 2，合法写者），旧窗口再点
「保存并退出」/ X / Esc 时，代次防覆盖门拒绝旧表单落盘 → ``_write_config`` 返回 False →
``closeEvent`` ignore、``reject`` 不关窗，用户手上只剩"杀进程"一条路；而提示还把
"代次落后"说成"配置未能写入磁盘"，把排查方向指错。

本模块把"关窗前的最后一次落盘"收口成一处，三种结局各自明确：

- **已落盘**：照常关窗，``_apply_autostart`` 一并应用（它抛异常时不放行异常——见下）；
- **失败 + 用户选「继续编辑」**：不关窗，草稿一个字节都不动（默认钮与 Esc 都落在这一支，
  误触不会丢改动）；
- **失败 + 用户选「放弃未保存的改动并关闭」**：不再往磁盘写任何东西，窗口照常关闭。

文案按**失败类别**（``settings_slot_config.SaveFailure.kind``）分：代次落后说的是"这只
桌宠已被重新生成 / 设置在别处更新过，请重新打开设置"；档案不可信说的是"为避免覆盖，**未
写入这只桌宠的档案**"（全局那一半写没写由 ``slot_written`` / ``global_written`` 在正文里
如实说——``save()`` 先写档案再写主配置，坏档案挡住档案那一路时全局那半常常已经落盘了）；
表单校验没过说的是布局诊断；开机自启（落盘之后的 OS 侧收尾）出错说的是"设置已保存、登录项
可能没生效"；只有真正的锁/写盘失败才说"配置未能写入磁盘"。

**放弃的边界**：只放弃**还没写成功**的部分。失败的 ``save()`` 先写档案、再写主配置，所以
档案那一路被代次门挡住时，全局那一半通常已经落盘了——它不会撤回，文案必须如实说出来
（``SaveFailure.slot_written`` / ``global_written``）。"已回滚"是做不到的承诺，界面不许许。

**放弃必须真的作废草稿**（2026-10-11 增量审查 CF01）：关窗只关掉窗口，草稿留在配置面上
——进程内 fallback（设置进程隔离关闭 / ``startDetached`` 失败）下，设置窗与运行期共用
**同一个** ``SlotRoutedConfig``（``app.py`` 把它挂在 ``PetInstance`` 上，``modern_settings_
dialog`` 的 ``route_settings_config`` 对已路由对象原样返回），而 ``Config.set()`` 改的就是
那份内存。只记 ``_close_decided`` 就关窗，待写草稿会留在那里，下一次**无关**保存（改播放
速度）把它一起 flush 落盘：用户明确放弃过的改动重新生效。所以选放弃时调用
:func:`discard_unsaved_drafts`：作废两路待写区、把共享内存退回成功基线并重读核对（不写盘、
不洗编辑代次、不回滚已写成功的那一半）。核对不上时**可见地**说明"这次没能核对磁盘"
（:func:`notify_discard_unverified`）——作废是真的，磁盘现状没核对也是真的，两句话都要有。

**未预期异常不静默**：``_write_config`` 抛异常时不再"记一笔日志就当作写成功放行"（那是
静默丢草稿），而是同样把决定交回用户；此时是否已有部分写入**无法确认**，文案比"一项都
没写"更弱。``_apply_autostart`` 是同一条纪律的第二处：它跑在落盘**之后**，抛异常时设置
已经在盘上（所以文案是"设置已保存、自启没成"），但异常一旦穿出关闭路径，这一次关闭就
永远没有结果（点 X 没反应）——同样收进这一组出口。

**再入纪律**：Qt 的 ``closeEvent`` 内部会转成 ``reject()``，落盘那条路上两者都会走本闸门；用户在关闭
那一刻做的决定记在 ``host._close_decided`` 上（由本模块持有语义）：重入只关窗，不再保存、
不再弹第二个框（历史实现里 X 关闭会把整表写回两次）。用户选「继续编辑」时**不**记这个
决定——下一次关闭必须重新走一遍保存，否则草稿会被静默丢掉。

**右上角 X 不保存（2026-11-30 用户口径）**：点 X 是"离开，不落盘"，与「保存并退出」
/ Esc（"落盘，落不成让用户选"）是两件事，所以另开 :func:`discard_before_close`：
有未保存改动时先提醒一次（「继续编辑」是默认钮与 Esc 钮，「仍然退出」只由明确点击
触发），选退出就**丢弃改动**关窗——落盘一步都不走，走的是已有的放弃出口
（:func:`discard_unsaved_drafts`，与保存失败时那条「放弃未保存的改动并关闭」同一份）。
"有没有未保存改动"只有一处判据：:func:`has_unsaved_changes` 拿构造期末尾记下的
表单基线（:func:`note_form_baseline`）比对控件现值，不另造第二套脏标记。真实点 X 与
程序化关闭（退出收尾的 ``closeAllWindows``、产品自己的 ``close()``）由
:func:`is_user_close` 分开：只有前者改语义，后者维持原样。

**判据覆盖到"不在普通控件里"的三处编辑器（2026-11-30 边界补丁）**：菜单布局树、快捷
启动列表、台词编辑器的值都不在 ``QLineEdit`` / ``QComboBox`` 这类普通控件状态里——
``_write_config`` 读的是 ``MenuLayoutEditor.value()``、``QuickLaunchEditor.apps()`` 与
``_dialogue_scope_buffer``。只按普通控件比对，改了这三处再点 X 就是"改动被丢弃却
不提醒"。所以基线里另记一份 :func:`_structural_state`：三处各自**保存时真正读的那份
值**（序列化后的布局树 / 应用表的身份三元组 / 台词各编辑层的文本），照旧只在
:func:`has_unsaved_changes` 这一处比对。**不**拿"发过 ``changed`` 信号"当脏判据：那只
在改动发生的那一拍成立，回答不了"现在是否与基线相同"（拖回去、删掉再建都不会消掉它）。

**异步回填不制造误报（同一批的第二处边界）**：有些行由后台查询在上屏之后回填（余额
档位、模型列表这类），回填把条目重排一遍、把同一份选中值重新指一次，序号跟着变但保存
值一寸没动。下拉的判据因此只认**保存值**（``currentData()``）与它显示的那句话，序号与
条目表不进判据——见 :func:`_select_state`。选"排除"而不是"基线延后生效"的理由：回填
没有统一的完成信号（探测线程、钥匙串补读、`QTimer.singleShot` 各来各的），"延后"要么
猜一个时刻、要么把用户在回填之前做的真改动一起洗进基线（那是**漏判**，方向比多问一句
危险）；排除的只是回填唯一会动的那两位，真改动（换一个选中值 / 改一行字）照样判得出来。

**会话结束（注销/关机）另走一条**：Qt 在 ``aboutToQuit`` 之后还会 ``closeAllWindows``，
设置窗因此照样进 ``closeEvent``；那时**不许**弹任何模态框（关机流程会被一个没人看的框挂
住），也不重试、不碰系统登录项。判据用现成的进程级标记 ``pet.webm_clip.session_ending``
（issue #111 的"关机窗口里不派生、不阻塞"纪律同一个标记），走 :func:`_session_end_close`：
最大 best-effort 试一次落盘、失败只**如实记日志**、然后放行关窗——不假装保存成功，也不
把旧快照盖到别人新值上（落盘仍走 ``Config.save`` 的目录锁 + 锁内重读递归合并）。
"""

from __future__ import annotations

import logging

from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QComboBox,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QTextEdit,
    QWidget,
)

from .settings.popup import ModernSelect
from .webm_clip import session_ending
from .settings_slot_config import (
    SAVE_FAILURE_AUTOSTART,
    SAVE_FAILURE_DISK,
    SAVE_FAILURE_LAYOUT,
    SAVE_FAILURE_PROFILE,
    SAVE_FAILURE_STALE,
    SAVE_FAILURE_UNKNOWN,
    SaveFailure,
    save_failure_of,
)

__all__ = [
    "CLOSE_DISCARD",
    "CLOSE_KEEP_EDITING",
    "CLOSE_SAVED",
    "DISCARD_LABEL",
    "DISCARD_UNVERIFIED_TITLE",
    "EXIT_ANYWAY_LABEL",
    "KEEP_LABEL",
    "UNSAVED_TITLE",
    "build_save_failure_box",
    "build_unsaved_box",
    "confirm_discard_unsaved",
    "confirm_exit_without_saving",
    "discard_before_close",
    "discard_unsaved_drafts",
    "discard_unverified_copy",
    "failure_of",
    "has_unsaved_changes",
    "is_user_close",
    "layout_failure",
    "note_form_baseline",
    "notify_discard_unverified",
    "save_before_close",
]

#: 三条结局：已落盘 / 用户放弃未保存的改动 / 用户要留在窗口里继续改。
CLOSE_SAVED = "saved"
CLOSE_DISCARD = "discard"
CLOSE_KEEP_EDITING = "keep-editing"

SAVE_TITLE = "保存失败"
STALE_TITLE = "设置未保存：这只桌宠已重新生成"
KEEP_LABEL = "继续编辑"
#: 破坏性动作的按钮文案自写而不用 StandardButton：产品没装 Qt 中文翻译（仓库内无
#: QTranslator），标准按钮在中文界面上仍显示 "Yes"/"Discard"，破坏性操作不该让人猜。
DISCARD_LABEL = "放弃未保存的改动并关闭"
#: 两条出口的语义写在正文里（按钮文案只够说"放弃什么"）：默认那支永远是保留草稿。
KEEP_HINT = "选择「继续编辑」则窗口保留原样，本次改动一个字节都不会丢；"

STALE_HEADLINE = ("这只桌宠已被重新生成（或它的设置已在别处更新），本窗口里的改动属于上一代，"
                  "没有写入它的档案。")
STALE_NEXT = "关闭本窗口后重新打开「桌宠设置」，看到的就是最新一代的设置。"
#: 坏档案这一句**只说这只桌宠的档案**：全局那一半此时可能已经写成功（``save()`` 先写档案
#: 再写主配置），"本次一个字节都没写"只对档案成立、对全局不成立——写没写由
#: ``SaveFailure.slot_written`` / ``global_written`` 在正文里如实说（实机审查发现的自相矛盾）。
PROFILE_HEADLINE = ("这只桌宠的设置档案不可信（已损坏或版本不受支持）。为避免覆盖它，"
                    "未写入这只桌宠的档案。")
DISK_HEADLINE = "配置未能写入磁盘，改动可能在重启后丢失。"
UNKNOWN_HEADLINE = "保存时出现未预期的错误，改动可能没有完整写入，也可能一项都没写。"
#: 开机自启是**落盘之后**的 OS 侧收尾：它出错时设置本身已经保存，所以既不能说"没写成"，
#: 也不能让异常穿出关闭路径（那时窗口会变成"点 X 没反应"）。
AUTOSTART_TITLE = "开机自启未生效"
AUTOSTART_HEADLINE = "设置已经保存，但应用「开机自启」时出错：登录项可能没有生效。"
LAYOUT_TITLE = "菜单布局未保存"
LAYOUT_HEADLINE = "菜单布局无效，本次改动没有保存："
#: 放弃完成了、但"共享视图就是磁盘现状"这句话**核对不上**时的可见诊断标题。
DISCARD_UNVERIFIED_TITLE = "改动已放弃，但没能核对磁盘"
#: 右上角 X 的提醒（2026-11-30 用户口径）：**不保存**，只是先说一句再走。
UNSAVED_TITLE = "设置没有保存"
UNSAVED_HEADLINE = "这个窗口里有还没保存的改动。"
UNSAVED_HINT = ("选择「继续编辑」回到窗口，本次改动一个字节都不会丢；"
                "选择「仍然退出」则丢弃本次改动，磁盘上的设置保持原样。")
#: 破坏性出口的文案和 :data:`DISCARD_LABEL` 同一条理由自写：产品没装 Qt 中文翻译。
EXIT_ANYWAY_LABEL = "仍然退出"
#: 表单基线挂在宿主上的属性名（构造期末尾记一次，X 关闭时拿来比对）。
FORM_BASELINE_ATTR = "_form_value_baseline"
#: 「不是值控件」/「已随旧页销毁」的哨兵：既区分"没这项"，也允许合法的 ``None`` 值。
_NOT_TRACKED = object()
#: 基线表里"三处结构编辑器"那一格的键（它们不是控件，见 :func:`_structural_state`）。
_STRUCTURAL_KEY = object()
#: 结构编辑器状态读不出来（异常已记日志）：拿它比任何一份读得出来的状态都算"变了"。
_UNREADABLE = object()


def layout_failure(diagnostics) -> SaveFailure:
    """表单校验没过（``_write_config`` 的第一道门：菜单布局无法解析）。

    这不是写盘失败，但同样是"保存没成"——走同一条出口，用户照样能看到明确的
    「放弃未保存的改动并关闭」，而不是被一个弹完提示还关不掉的窗口困住。
    """
    return SaveFailure(kind=SAVE_FAILURE_LAYOUT, status="menu-layout",
                       reason="、".join(str(item) for item in (diagnostics or ()))
                       or "布局无法解析")


def failure_of(host) -> SaveFailure:
    """这次 ``_write_config`` 失败的如实描述。

    宿主自己记的那份优先（``host._write_failure``：菜单布局校验这类保存**之前**的闸门），
    其次是配置面记的那份（``SlotRoutedConfig.last_save_failure``）；两份都没有时按"未能
    写入磁盘"如实上报——**不猜**类别。
    """
    recorded = getattr(host, "_write_failure", None)
    if isinstance(recorded, SaveFailure):
        return recorded
    config = getattr(host, "config", None)
    return (save_failure_of(config)
            or SaveFailure(kind=SAVE_FAILURE_DISK,
                           path=str(getattr(config, "path", "") or "")))


def _headline(failure: SaveFailure) -> str:
    if failure.kind == SAVE_FAILURE_STALE:
        return STALE_HEADLINE
    if failure.kind == SAVE_FAILURE_PROFILE:
        return PROFILE_HEADLINE
    if failure.kind == SAVE_FAILURE_LAYOUT:
        return LAYOUT_HEADLINE + (failure.reason or "布局无法解析")
    if failure.kind == SAVE_FAILURE_UNKNOWN:
        return UNKNOWN_HEADLINE
    if failure.kind == SAVE_FAILURE_AUTOSTART:
        return AUTOSTART_HEADLINE
    return DISK_HEADLINE


def _title(failure: SaveFailure) -> str:
    if failure.kind == SAVE_FAILURE_STALE:
        return STALE_TITLE
    if failure.kind == SAVE_FAILURE_LAYOUT:
        return LAYOUT_TITLE
    if failure.kind == SAVE_FAILURE_AUTOSTART:
        return AUTOSTART_TITLE
    return SAVE_TITLE


def _discard_note(failure: SaveFailure) -> str:
    """「放弃」到底放弃了什么：写成的部分如实点名，写不成的如实说，不许讲"已回滚"。"""
    if failure.kind == SAVE_FAILURE_UNKNOWN:
        return ("「放弃未保存的改动并关闭」只关窗口、不再写盘：本次是否已有部分写入"
                "无法确认。")
    if failure.kind == SAVE_FAILURE_AUTOSTART:
        # 设置已经落盘：这里没有"未保存的改动"可放弃，如实说清按钮在这里的含义。
        return ("「放弃未保存的改动并关闭」在这里等于直接关窗口：本次设置已经写入、不会撤回，"
                "只是开机自启仍是没生效的状态。")
    written = []
    if failure.slot_written:
        written.append("这只桌宠的独立设置")
    if failure.global_written:
        written.append("全局设置")
    if not written:
        return "「放弃未保存的改动并关闭」只关窗口、不再写盘：本次改动一项都没写入。"
    return ("「放弃未保存的改动并关闭」只关窗口、不再写盘：尚未写入的改动会丢掉，"
            "本次已经写入的部分（" + "、".join(written) + "）不会撤回。")


def _detail(failure: SaveFailure) -> str:
    """正文：先给恢复路径（代次落后要重开窗口），再回答"放弃放弃了什么"，末附路径。"""
    parts = []
    if failure.kind == SAVE_FAILURE_STALE:
        parts.append(STALE_NEXT)
    parts.append(KEEP_HINT + _discard_note(failure))
    if failure.path:
        parts.append("配置路径：" + failure.path)
    return "\n\n".join(parts)


def build_save_failure_box(parent, failure) -> tuple[QMessageBox, QPushButton, QPushButton]:
    """构造保存失败框（不 exec，便于断言文案与按钮语义）。

    按钮语义固定：``keep``（继续编辑）是默认钮**且**是 Esc 钮——非破坏性动作占默认位，
    误触回车/Esc 只会留在窗口里；``discard`` 是明确的破坏性出口。两者都不含糊，用户
    不必靠猜哪个是"安全"的。
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(_title(failure))
    box.setText(_headline(failure))
    box.setInformativeText(_detail(failure))
    keep = box.addButton(KEEP_LABEL, QMessageBox.ButtonRole.AcceptRole)
    discard = box.addButton(DISCARD_LABEL, QMessageBox.ButtonRole.DestructiveRole)
    box.setDefaultButton(keep)
    box.setEscapeButton(keep)
    return box, keep, discard


def confirm_discard_unsaved(parent, failure) -> bool:
    """弹失败框并返回用户是否选择「放弃未保存的改动并关闭」（继续编辑/关框一律 False）。

    框用完即排删除：用户在同一个窗口里反复点「保存并退出」时不该攒下多个隐藏的
    QMessageBox 子对象（``clickedButton()`` 在 ``deleteLater`` 排队期间仍然有效）。
    """
    box, _keep, discard = build_save_failure_box(parent, failure)
    try:
        box.exec()
        return box.clickedButton() is discard
    finally:
        box.deleteLater()


def _discard_and_close(host) -> None:
    """放弃草稿并记下决定（失败出口与右上角 X 共用这一份，别写第二遍）。

    放弃必须是"真的放弃"：关窗只关掉窗口，草稿还留在共享的配置面上（进程内 fallback
    下那份视图在设置窗关掉之后仍被运行期使用，见 ``discard_unsaved_drafts``）。作废
    要与磁盘核对，核对不上就**可见地**说明"这次没能核对磁盘"——不许只写日志、更不许
    假称放弃完全成功。
    """
    host._close_decided = True
    verified, path = discard_unsaved_drafts(host)
    if not verified:
        notify_discard_unverified(host, path)


def _decide(host, failure: SaveFailure) -> str:
    """按用户的选择收口：放弃 → **作废还没写成功的草稿**并记下决定（调用方随即关窗）。"""
    if not confirm_discard_unsaved(host, failure):
        return CLOSE_KEEP_EDITING
    _discard_and_close(host)
    return CLOSE_DISCARD


def _host_failure(host, status: str, reason: str, *, kind: str) -> SaveFailure:
    """界面层自己发现的失败（保存/收尾步骤抛异常）：路径取宿主配置面，类别由调用方给。"""
    config = getattr(host, "config", None)
    return SaveFailure(kind=kind, status=status, reason=reason,
                       path=str(getattr(config, "path", "") or ""))


def discard_unsaved_drafts(host) -> tuple[bool, str]:
    """把"这次关闭里还没写成功"的草稿真的作废掉（配置面那一层见两个同名方法）。

    宿主配置面没有这套 API（测试替身 / 老宿主）时返回 ``(True, "")``：那些宿主本来
    就没有"留在内存里、会被后续无关保存顺手 flush 的待写草稿"这一层。

    配置面抛未预期异常时返回 ``(False, path)``：草稿可能只作废了一半，按"没能核对"
    如实上报，绝不静默当作成功。
    """
    config = getattr(host, "config", None)
    discard = getattr(config, "discard_unsaved_drafts", None)
    path = str(getattr(config, "path", "") or "")
    if not callable(discard):
        return True, ""
    try:
        verified, failed_path = discard()
    except Exception:
        logging.exception("放弃未保存的改动：作废草稿 / 重读磁盘失败")
        return False, path
    return bool(verified), str(failed_path or path)


def discard_unverified_copy(path: str) -> str:
    """"草稿作废了、但没能核对磁盘"的正文（先分开给测试读，避免只能靠弹真框断言）。"""
    text = ("本窗口里尚未保存成功的改动已经作废，它们不会再被写回磁盘。\n\n"
            "但放弃时重读配置以核对磁盘现状这一步失败了（目录锁被占用，或配置文件读不到 / "
            "内容不可信——具体原因在日志里），所以这次**没能核对磁盘**现状。")
    if path:
        text += "\n\n配置路径：" + path
    return text


def notify_discard_unverified(parent, path: str) -> None:
    """放弃完成、但没能与磁盘核对的**可见**诊断（不允许用一条日志代替）。

    用 ``QMessageBox.warning``：通知型、返回值无分支，与 ``_apply_autostart`` 的
    「开机自启设置失败」同一族；测试里这条静态方法被 conftest 换成 no-op，真框的
    可见性由 ``test_discard_unverified_notice_is_a_real_visible_box`` 用真 exec 证明。
    """
    QMessageBox.warning(parent, DISCARD_UNVERIFIED_TITLE, discard_unverified_copy(path))


def _session_end_close(host) -> str:
    """会话结束（注销/关机）时的关闭：最大 best-effort，**绝不**弹框、不重试、不延迟。

    Qt 在 ``aboutToQuit`` 之后还会 ``closeAllWindows``，所以这条路径照样会进设置窗的
    ``closeEvent``。普通闸门在这里是危险的：失败框 ``exec()`` 是模态循环，会把关机流程
    挂在一个没人看的框上（系统最终强杀进程，用户看到的只是"关机卡住"）；重试同理。

    做法：**试一次**落盘（仍然走 ``Config.save`` 的目录锁 + 锁内重读递归合并——不会把旧
    快照盖到别人刚写的新值上），失败就如实记日志。既不假装保存成功，也不阻塞关机。
    **跳过开机自启收尾**：那是 OS 侧写入，关机窗口里既无意义又可能卡住（`autostart.set_enabled`
    失败时还会弹框），配置值本身已落盘，下次启动的 ``_check_autostart_wanted`` 会按新值收敛。

    返回 :data:`CLOSE_SAVED` = "这次关闭已经做过决定，调用方照常关窗"（成功与否由日志如实
    记录；关机后界面已不存在，能留下证据的只有日志）。
    """
    host._close_decided = True
    logging.info("会话结束：设置窗按最大 best-effort 收口（不弹框、不重试、跳过开机自启收尾）")
    try:
        saved = bool(host._write_config())
    except Exception:
        logging.exception("会话结束：关闭设置时保存配置抛出未预期异常")
        saved = False
    if saved:
        logging.info("会话结束：设置已写入磁盘（开机自启按新值在下次启动收敛）")
    else:
        logging.warning("会话结束：设置未能写入磁盘，本次不阻塞关机（未保存的改动会丢）")
    return CLOSE_SAVED


def save_before_close(host) -> str:
    """关闭前的统一闸门：落盘 → 失败时弹「继续编辑（默认）/ 放弃未保存的改动并关闭」。

    返回 :data:`CLOSE_SAVED` / :data:`CLOSE_DISCARD` / :data:`CLOSE_KEEP_EDITING`。前两者
    都表示"这次关闭已经做过决定"（``host._close_decided`` 记一次，重入只关窗），调用方
    照常 ``accept()`` / ``reject()`` 即可；``CLOSE_KEEP_EDITING`` 时调用方**必须**不关窗
    （草稿留在控件里）。

    **会话结束（注销/关机）先分支**：那时 Qt 正在 ``closeAllWindows``，本闸门的失败框是
    模态循环——不许弹，走 :func:`_session_end_close` 的最大 best-effort 出口。
    """
    if getattr(host, "_close_decided", False) or getattr(host, "_saved_via_button", False):
        # 本次关闭已经做过决定；或落盘已由窗口外的入口完成（「恢复默认设置」）——后者
        # 再走一遍 ``_write_config`` 就是拿控件里那份**重置前**的旧值覆盖刚写下的默认值。
        return CLOSE_SAVED
    if session_ending():
        # 会话结束：不弹框、不重试、不延迟（见 ``_session_end_close``）。
        return _session_end_close(host)
    try:
        ok = bool(host._write_config())
    except Exception:
        # 未预期异常：不知道写到哪一步了。**不许**记一笔日志就当成功放行（那是静默丢草稿），
        # 也不许自动重试/自动回滚——把决定交给用户，同时把"是否已部分写入无法确认"说清楚。
        logging.exception("关闭设置时保存配置失败")
        return _decide(host, _host_failure(host, "unexpected-exception",
                                           "保存过程中抛出未预期异常",
                                           kind=SAVE_FAILURE_UNKNOWN))
    if not ok:
        return _decide(host, failure_of(host))
    try:
        host._apply_autostart()
    except Exception:
        # 开机自启在**落盘之后**，所以它抛异常时设置已经在盘上（草稿不丢）；但异常若穿出
        # 关闭路径，Qt 槽这一拍就永远没有结果——窗口又变成"点 X 没反应"。同样走这一组出口，
        # 文案如实说"设置已保存、自启没成"（不能沿用"改动可能没写入"那套）。
        # 边界核实：``autostart.enable/disable`` 只吞 ``OSError``（`pet/autostart.py::enable` / `::disable` / `::set_enabled`），
        # ``plistlib.dump`` / ``_win_command`` / ``_linux_desktop_content`` 抛的其它异常、以及
        # 宿主或测试注入的 ``set_enabled`` 替身都会原样冒出来——**没有**"永不抛"的保证。
        logging.exception("关闭设置时应用开机自启失败")
        return _decide(host, _host_failure(host, "autostart-exception",
                                           "设置已写入磁盘，但应用「开机自启」时抛出未预期异常",
                                           kind=SAVE_FAILURE_AUTOSTART))
    host._close_decided = True
    return CLOSE_SAVED


# ------------------------------------------------- 右上角 X：不保存，先提醒一次
def is_user_close(event) -> bool:
    """这次关闭是不是用户自己按的右上角 X（Alt+F4 同一条：窗口系统发起的关闭）。

    判据是 Qt 的 ``spontaneous``：窗口管理器发来的关闭事件带这个标记（实测：Windows 下
    对窗口 ``PostMessage(WM_CLOSE)``，``closeEvent`` 里读到 ``spontaneous() is True``），
    程序化关闭（退出收尾的 ``closeAllWindows``、产品自己的 ``close()``、``accept()``）
    不带。后者一律维持原语义——那些路径不是"用户点了 X"。
    """
    spontaneous = getattr(event, "spontaneous", None)
    return bool(spontaneous and spontaneous())


def _frozen(value):
    """把控件的值状态冻住：``currentData()`` 可能返回与配置共享的 dict/list。"""
    if isinstance(value, (str, int, float, bool, type(None), tuple, frozenset)):
        return value
    return repr(value)


def _alive(widget) -> bool:
    """控件还在不在：域重建后注册表里的控件可能已随旧页销毁（见 :func:`_control_state`）。"""
    if widget is None:
        return False
    import shiboken6

    return bool(shiboken6.isValid(widget))


def _select_state(kind: str, control):
    """下拉的判据：**保存值**（``currentData``）加它显示的那句话——**不含序号**。

    ``_write_config`` 落盘的是 ``currentData()``；序号（``currentIndex()``）与条目表
    不是保存值的一部分。上屏后异步回填的行（余额档位、模型列表这类）只是把条目重新
    排一遍、把同一份选中值重新指一次，序号就跟着变位——把序号算进判据只会把"用户没
    改过"说成改过（点 X 多问一句），不增加任何判据能力。这就是"排除异步回填控件"的
    落地方式：不逐个点名控件（点名单漏一个就漏一次判断），而是排除它们唯一会动的东西。
    显示文案仍留在判据里：数据为 ``None`` 的下拉（条目不带 data）只能靠它分辨选中项。
    """
    return (kind, _frozen(control.currentData()), control.currentText())


def _control_state(control):
    """"值控件"的当前状态；不是值控件、或已随旧页销毁时返回 :data:`_NOT_TRACKED`。

    死控件守卫与 ``settings_default_marks._control_value`` 同一纪律：域重建后注册表里
    的控件可能已随旧页销毁（C++ 已删、Python 壳还在），摸它就是 RuntimeError。
    """
    if not _alive(control):
        return _NOT_TRACKED
    if isinstance(control, ModernSelect):
        # 自绘下拉（QAbstractButton 子类、不可勾选）：值在 currentData。
        return _select_state("select", control)
    if isinstance(control, QComboBox):
        return _select_state("combo", control)
    if isinstance(control, QAbstractButton):
        return ("checked", control.isChecked()) if control.isCheckable() else _NOT_TRACKED
    if isinstance(control, QAbstractSpinBox):
        return ("spin", control.text())
    if isinstance(control, QLineEdit):
        return ("line", control.text())
    if isinstance(control, (QPlainTextEdit, QTextEdit)):
        return ("text", control.toPlainText())
    if isinstance(control, QSlider):
        return ("slider", control.value())
    return _NOT_TRACKED


# ---------------------------------------- 不在普通控件里的三处编辑器（保存值同源）
def _menu_layout_state(editor):
    """菜单布局树：``MenuLayoutEditor.value()`` 序列化后的那份结构。

    ``value()`` 就是 ``_write_config`` 写进 ``context_menu_layout`` 的那份值（缩进层级
    与勾选状态都在 ``nodes`` 里），所以"现在与基线是否相同"问的就是落盘会发生什么变化。
    """
    if not _alive(editor):
        return _NOT_TRACKED
    return repr(editor.value())


def _quick_launch_state(editor):
    """快捷启动：``QuickLaunchEditor.apps()`` 的身份三元组，按列表顺序。

    列表项是 ``QListWidgetItem`` 不是控件，普通判据摸不到；``apps()`` 就是写进
    ``quick_launch_apps`` 的那份值。顺序即菜单顺序，所以按顺序取而不是排序。
    """
    if not _alive(editor):
        return _NOT_TRACKED
    return tuple(
        tuple(sorted((str(key), str(value)) for key, value in dict(app).items()))
        for app in editor.apps()
    )


def _dialogue_state(host):
    """台词编辑器：各编辑层缓冲的文本（``{层: {事件: 文本}}``）。

    编辑框本身是 ``QPlainTextEdit``、已被普通判据覆盖；这里补的是**不在编辑框里**的
    那一半——切层时 ``_dialogue_flush_scope`` 把该层编辑内容写进 ``_dialogue_scope_buffer``，
    切回去之后编辑框显示的又是另一层，用户改过的那一层只剩缓冲里这一份。不比对缓冲，
    "在 DSH 专属层改一句、切回全局层再点 X"就是静默丢改动。
    """
    buffer = getattr(host, "_dialogue_scope_buffer", None)
    if not isinstance(buffer, dict):
        return _NOT_TRACKED
    return tuple(sorted(
        (str(scope),
         tuple(sorted((str(key), str(value)) for key, value in values.items()))
         if isinstance(values, dict) else repr(values))
        for scope, values in buffer.items()
    ))


def _structural_state(host):
    """三处结构编辑器的当前状态（宿主没有那个编辑器时该格为 :data:`_NOT_TRACKED`）。

    读失败（脏数据的缓冲、编辑器内部抛异常）时返回 :data:`_UNREADABLE` 并记日志：
    这一拍答不出"改没改"，就按**有改动**处理（点 X 多问一句），而不是让异常穿出
    ``closeEvent``——那样窗口连关都关不掉，正好是本模块要消灭的那个病。
    """
    try:
        return (
            _menu_layout_state(getattr(host, "menu_layout_editor", None)),
            _quick_launch_state(getattr(host, "quick_launch_editor", None)),
            _dialogue_state(host),
        )
    except Exception:
        logging.exception("读取结构编辑器状态失败：本次按「有未保存改动」处理")
        return _UNREADABLE


def _baseline_state(host, key):
    """基线表某一格对应的"现值"（控件格取控件状态，结构格取结构编辑器状态）。"""
    if key is _STRUCTURAL_KEY:
        return _structural_state(host)
    return _control_state(key)


def note_form_baseline(host) -> None:
    """记下"窗口刚打开时表单长什么样"——脏检查的**唯一**基线（构造期末尾调用一次）。"""
    baseline = {}
    for control in host.findChildren(QWidget):
        state = _control_state(control)
        if state is not _NOT_TRACKED:
            baseline[control] = state
    baseline[_STRUCTURAL_KEY] = _structural_state(host)
    setattr(host, FORM_BASELINE_ATTR, baseline)


def has_unsaved_changes(host) -> bool:
    """表单现值与打开时那份基线是否不同（= 有还没保存的改动）。

    覆盖两层：普通值控件（:func:`_control_state`）与三处结构编辑器（:func:`_structural_state`）。
    没有基线（测试替身 / 非设置窗宿主）时返回 ``False``：那种宿主没有"表单现值"这一层。
    基线之后才造出来的控件（打开后才构造的页）不计入——它们由构造代码按配置填好，
    与基线同源，不是用户的改动；已随旧页销毁的控件跳过（它不是表单的一部分）。
    """
    baseline = getattr(host, FORM_BASELINE_ATTR, None)
    if not baseline:
        return False
    for key, state in baseline.items():
        current = _baseline_state(host, key)
        if current is not _NOT_TRACKED and current != state:
            return True
    return False


def build_unsaved_box(parent) -> tuple[QMessageBox, QPushButton, QPushButton]:
    """构造右上角 X 的提醒框（不 exec，便于断言文案与按钮语义）。

    与 :func:`build_save_failure_box` 同一族：非破坏性的「继续编辑」是默认钮**且**是
    Esc 钮（误触回车/Esc 只会回到窗口），破坏性的「仍然退出」只由明确点击触发。
    """
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(UNSAVED_TITLE)
    box.setText(UNSAVED_HEADLINE)
    box.setInformativeText(UNSAVED_HINT)
    keep = box.addButton(KEEP_LABEL, QMessageBox.ButtonRole.AcceptRole)
    exit_anyway = box.addButton(EXIT_ANYWAY_LABEL, QMessageBox.ButtonRole.DestructiveRole)
    box.setDefaultButton(keep)
    box.setEscapeButton(keep)
    return box, keep, exit_anyway


def confirm_exit_without_saving(parent) -> bool:
    """弹提醒框并返回用户是否选择「仍然退出」（继续编辑/关框一律 False）。"""
    box, _keep, exit_anyway = build_unsaved_box(parent)
    try:
        box.exec()
        return box.clickedButton() is exit_anyway
    finally:
        box.deleteLater()


def discard_before_close(host) -> str:
    """右上角 X 的关闭闸门：**不保存**；有未保存改动时先提醒一次再走。

    返回 :data:`CLOSE_DISCARD`（调用方照常关窗）/ :data:`CLOSE_KEEP_EDITING`（不关窗，
    控件里的草稿原样保留）。:data:`CLOSE_SAVED` 只出现在会话结束那条分支上，含义同样是
    "可以关窗"。

    为什么不复用 :func:`save_before_close`：X 的语义是"离开、不落盘"，「保存并退出」/
    Esc 的语义是"落盘、落不成让用户选"——同一份闸门表达不了两件事，硬塞进去会让两条
    路径互相污染。落盘一步都不走；选退出时走已有的放弃出口（:func:`_discard_and_close`）。
    """
    if getattr(host, "_close_decided", False) or getattr(host, "_saved_via_button", False):
        # 本次关闭已经做过决定（含"落盘已由窗口外入口完成"）：只关窗，不再问、不再写。
        return CLOSE_DISCARD
    if session_ending():
        # 注销/关机：Qt 正在 closeAllWindows，提醒框是模态循环，不许弹。保持原语义的
        # 最大 best-effort 落盘——关机时把用户刚改的东西默默丢掉，连一句提醒的机会都没有。
        return save_before_close(host)
    if not has_unsaved_changes(host):
        host._close_decided = True
        return CLOSE_DISCARD
    if not confirm_exit_without_saving(host):
        # 用户要留在窗口里：**不**记 ``_close_decided``，下一次关闭必须重新问一遍。
        return CLOSE_KEEP_EDITING
    _discard_and_close(host)
    return CLOSE_DISCARD
