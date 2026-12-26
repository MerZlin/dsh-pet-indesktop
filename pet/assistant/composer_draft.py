# -*- coding: utf-8 -*-
"""编辑区与会话草稿之间的交接。

面板决定何时保存或恢复。这里决定眼前的输入属于哪份草稿，负责把文字、光标、
附件在编辑区和那份草稿之间往返。队列与撤回共用这一份绑定，键由 ComposerOwner
提供，文件和归属索引由 DraftStore 管理。
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path

from . import attachment_ref as attachment_ref_mod
from . import draft_store as draft_store_mod
from . import heavy_imports
from . import session as session_view
from .problem_notice import PROBLEM_DRAFT

log = logging.getLogger(__name__)
terminal_report = heavy_imports.lazy_module("pet.assistant.terminal_report")


def store_for_owner(panel, owner):
    """按编辑归属打开草稿，查询光标时不触碰面板的当前绑定。"""
    session = getattr(panel, 'session', None)
    return draft_store_mod.DraftStore(
        panel.config, owner.draft_key,
        character_id=str(getattr(session, 'character_id', '') or session_view.character_id()),
        owner_session_id=owner.session_id, branch_id=owner.branch_id)


class ComposerDraftMixin:
    def _init_composer_draft(self) -> None:
        #: B1b 上一次**成功落盘**的草稿签名 `(session_id, text, cursor_pos, 附件路径)`。
        #: 只在明确时机存草稿，签名没变就跳过写入（打字过程零磁盘写）。
        self._draft_sig: tuple | None = None
        #: 上一次草稿**没存下来**的原因（空串 = 没有未解决的问题）。它跨会话成立，
        #: 所以换会话之后还要接着说（见 `_report_leftover_draft_problem`）。
        self._draft_problem = ""
        #: 当前编辑归属复用的 `DraftStore`（会话与分支的绑定规则见 `_draft_store`）。
        self._draft_store_cache = None

    # ------------------------------------------------------------ B1b 草稿
    def _draft_store(self, *, owner=None):
        """本会话的草稿存储（**每会话 + 分支一份**）。没有会话 id / 没有可用目录 → None。

        同一个归属**复用同一个对象**：`DraftStore` 记着"盘上那份就是我刚写的"的
        stat 签名，复用它才能省掉"写完之后为了判坏文件又重读一次"（Windows 上 64KB
        要多花 ~14ms）。归属含 `(owner_session_id, branch_id)`，换分支就换对象，签名
        不会串到别人的文件上。外部登记表更新时，若编辑区已有装载内容（或本归属的
        排队项），仍沿用已装载的 store，避免把可见草稿改标到别的分支（N2）；显式
        传入 `owner`（撤回成功后绑定新分支）则直接按该归属重建。
        """
        cached = self._draft_store_cache
        if getattr(self, '_harness_lane_closed', False):
            # 释放后 hideEvent 仍可能保存，沿用释放前的归属。
            return cached
        explicit = owner is not None
        owner = owner if explicit else self._composer_owner()
        if cached is not None:
            same_owner = (cached.owner_session_id == owner.session_id
                          and cached.branch_id == owner.branch_id)
            if same_owner:
                return cached
            if (not explicit and cached.owner_session_id == owner.session_id
                    and self._editor_content_loaded(cached)):
                return cached
        if not self._editor_branch_known(owner):
            self._draft_store_cache = None
            return None
        if not owner.session_id:
            return None
        store = store_for_owner(self, owner)
        self._draft_store_cache = store
        return store

    def _editor_content_loaded(self, cached) -> bool:
        """这份已装载的 store 是否仍承载眼前输入区/队列里的内容（N2 合并归属）。"""
        if self.input_text() or self.attachment_paths:
            return True
        queue = getattr(self, "_turn_queue", None)
        if queue is None:
            return False
        try:
            items = queue.items()
        except Exception:  # noqa: BLE001
            return False
        return any(
            str(getattr(item, "session_id", "") or "") == cached.owner_session_id
            and str(getattr(item, "branch_id", "") or "") == cached.branch_id
            for item in items)

    def _editor_branch_known(self, owner) -> bool:
        if owner.branch_id or owner.session_id == self._current_session_id():
            return True
        self._show_draft_problem('无法确认会话分支，暂时不能保存草稿或排队。请连接引擎后重新打开会话。')
        return False

    def _composer_state(self) -> tuple:
        """输入区此刻的样子（文字 / 光标 / 附件路径）：存草稿与去重都用这一份。

        光标统一成完整正文（`input_text()`）里的 Qt UTF-16 坐标：折叠对象在文档里
        只占 1 个位置，换算走 `paste_fold.plain_cursor_position`，不在这里重算折叠。
        """
        cursor = self.input.textCursor().position()
        mapper = getattr(self.input, "plain_cursor_position", None)
        if callable(mapper):
            cursor = mapper(cursor)
        return (self.input_text(), cursor,
                tuple(str(path) for path in self.attachment_paths))

    def _set_composer_cursor_utf16(self, position) -> None:
        """按完整正文的 UTF-16 坐标把光标放回输入区，不拆代理对。

        面板的 `_set_composer_cursor`、草稿恢复、撤回合并与队列归还都走这一份映射：
        先把坐标夹进完整正文的 UTF-16 边界，再换算成折叠文档里的光标位置。
        """
        target = self._composer_document_cursor(position)
        cursor = self.input.textCursor()
        cursor.setPosition(target)
        self.input.setTextCursor(cursor)

    def _composer_document_cursor(self, position) -> int:
        """完整正文的 UTF-16 位置 → 输入框文档位置（折叠对象在文档里只占 1 位）。"""
        target = draft_store_mod.utf16_clamp_cursor(position, self.input_text())
        mapper = getattr(self.input, "plain_cursor_position", None)
        if not callable(mapper):
            return target
        document = self.input.document()
        last = max(0, document.characterCount() - 1)
        if "\ufffc" not in document.toPlainText():
            return min(target, last)
        lo, hi = 0, last
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if mapper(mid) <= target:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def _show_draft_problem(self, message: str, *, detail: str = "") -> None:
        """草稿问题也是**持续可见**的那一类（自动消失的失败提示等于没说）。

        与附件问题共用状态行上那一条提示条：它们说的是同一件事——"你眼前这份输入
        有问题，得你自己动手"。键 `PROBLEM_DRAFT` 让"草稿存好了"能把自己那一条撤掉，
        又不会顺手撤掉别人的问题（保存失败、补充未生效都挂在同一行上）。
        """
        self._set_problem(PROBLEM_DRAFT, message, detail=detail)

    def _stash_draft(self, *, owner=None, staged=None) -> bool:
        """存本会话草稿。队列合并和撤回可先提交快照 `staged`，完整写成后才更新输入区。

        显式 `owner` 用于撤回成功后把原文绑定到新 fork 分支（不跟着旧回合归属走）。

        **只在明确时机调用**（切会话之前 / 新建会话 / 关窗 / 隐藏 / 延迟释放 /
        发送失败 / 撤回 / 队列合并），这里既没有定时器也没有 `textChanged` 钩子：用户打字期间一次盘
        都不碰。同一个签名重复调也只写一次（`_draft_sig`），所以"隐藏 + 关窗"这类
        连着的时机不会写两遍。

        "发送成功"也走这条：那时输入区已经清空，写一份空草稿就等于把本会话草稿清掉
        （重试路径不清输入区，那份剩下的字仍然是草稿）——两种结果都由输入区此刻的
        真值决定，不靠猜。
        """
        store = self._draft_store(owner=owner)
        if store is None:
            return False
        try:
            text, cursor_pos, paths = self._composer_state() if staged is None else staged
            if staged is not None and (len(text.encode('utf-8')) > draft_store_mod.MAX_DRAFT_TEXT_BYTES
                                       or len(paths) > draft_store_mod.MAX_DRAFT_ATTACHMENTS):
                self._show_draft_problem('草稿超出保存上限，请先分开处理正文或附件。')
                return False
            sig = (store.session_id, text, cursor_pos, paths)
            if sig == self._draft_sig:
                return True
            refs = [attachment_ref_mod.make_ref(path) for path in paths]
            result = store.write(text, cursor_pos=cursor_pos, refs=refs)
        except Exception:  # noqa: BLE001 - 存草稿是旁路：炸了不许影响打字与发送
            log.exception("草稿保存失败")
            self._draft_sig = None
            self._draft_problem = "存草稿时出现意外错误"
            message, detail = terminal_report.draft_failed_unexpected_text()
            self._show_draft_problem(message, detail=detail)
            return False
        if not result.ok:
            self._draft_sig = None
            self._draft_problem = result.reason or terminal_report.DRAFT_FAILED_STATE
            message, detail = terminal_report.draft_failed_text(result.reason)
            self._show_draft_problem(message, detail=detail)
            return False
        if staged is not None and result.truncated:
            self._draft_sig = None
            self._show_draft_problem('草稿保存不完整，请先分开处理正文或附件。')
            return False
        if result.saved:
            # 首轮只有草稿时也要留下会话身份，否则重开会另起 ID，草稿在盘上却不可达。
            if not self._ensure_session_created():
                self._draft_sig = None
                message, detail = terminal_report.draft_session_failed_text()
                self._show_draft_problem(message, detail=detail)
                return False
        self._draft_sig = sig
        self._draft_problem = ""
        if result.notes:
            self._show_draft_problem("；".join(result.notes))
        else:
            # 这次存下来了：上一条"草稿没能保存"的问题不再成立（别人的问题不许跟着走）。
            self._clear_problem(PROBLEM_DRAFT)
        return True

    def _rebind_draft(self, *, owner=None):
        self._draft_store_cache = None
        self._draft_sig = None
        return self._draft_store(owner=owner)

    def _stash_before_recall(self) -> bool:
        """沿用已装载的绑定。空编辑区不清盘上的旧稿，保存不完整时保留输入。"""
        state = self._composer_state()
        text, _, paths = state
        if not text and not paths:
            return True
        if not self._stash_draft(staged=state):
            return False
        self._detach_composer()
        return True

    def _rebind_draft_for_owner(self, owner):
        """撤回成功：把草稿归属显式切到新 ComposerOwner 并重建 store。"""
        return self._rebind_draft(owner=owner)

    def _stash_draft_for_owner(self, owner) -> bool:
        """撤回成功：原文与附件显式写到新 ComposerOwner 的草稿键。"""
        return self._stash_draft(owner=owner)

    @contextmanager
    def _submitting_editor(self, revision, sent_paths):
        """未知分支要等受理才恢复目标稿。恢复前取出等待期间仍属用户的编辑。"""
        from . import message_recall

        with message_recall.submitting_editor(self) as submission:
            yield submission
            if not submission.accepted or submission.identity is None:
                return
            text, cursor, paths = self._composer_state()
            if revision is not None:
                if self.input.document().revision() == revision:
                    text = ''
                sent = set(sent_paths)
                paths = tuple(path for path in paths if Path(path) not in sent)
        # submitting_editor 此时已恢复目标稿，保留它已核验的附件和文字。
        if not text and not paths:
            return
        if text:
            target = self.input_text()
            self.set_input_text(f'{text}\n\n{target}' if target else text)
            self._set_composer_cursor_utf16(cursor)
        if paths:
            from ..chat.attachments import validate_attachment_additions

            new = [Path(path) for path in paths if Path(path) not in self.attachment_paths]
            added, _ = validate_attachment_additions(self.attachment_paths, new)
            if added == new or not self._hold_unmerged_attachments(new):
                self.attachments.attachment_paths[:0] = new
                self.attachments.refresh()
                self.attachments.changed.emit()
        self._stash_draft()

    def _restore_draft(self) -> None:
        """把**这个会话**的草稿填回输入区（文字 + 光标 + 真能用的附件）。

        顺序是硬的：先逐个 `resolve` 确认附件，`OK_ORIGINAL` 才挂回托盘；再有话
        说话。恢复不了的附件一律**丢弃**并持续可见地说清是哪几个、为什么——绝不
        把变了的文件静默挂上去（那等于偷偷换掉用户的输入）。文字与附件互不牵连：
        附件全丢也要把字恢复回来。
        """
        if self._busy and self._draft_store_cache is None:
            from . import message_recall

            if message_recall.editor_handoff_pending(self):
                return
        store = self._rebind_draft()
        if store is None:
            self._detach_composer()
            return
        try:
            read = store.read()
        except Exception:  # noqa: BLE001 - 读草稿不许挡住换会话
            log.exception("草稿读取失败")
            self._detach_composer()
            self._show_draft_problem("草稿读不出来（意外错误）：这次没能恢复输入区")
            return
        if read.state == draft_store_mod.READ_DISABLED:
            # 没有草稿通道：不碰输入区（保存侧会如实报"草稿没能保存"）。
            return
        self._detach_composer()
        if read.state == draft_store_mod.READ_MISSING:
            self._report_leftover_draft_problem()
            return
        if read.draft is None:
            self._show_draft_problem(
                f"草稿读不出来：{read.reason}" if read.reason else "草稿读不出来")
            return
        draft = read.draft
        self.set_input_text(draft.text)
        if draft.text:
            self._set_composer_cursor_utf16(draft.cursor_pos)
        kept, dropped = [], []
        for ref in draft.refs:
            try:
                result = attachment_ref_mod.resolve(ref)
            except Exception:  # noqa: BLE001 - 一个附件判定失败不许拖垮整份草稿
                log.exception("草稿附件判定失败")
                dropped.append(f"{ref.name or '附件'}：没法确认还是原来那份")
                continue
            if result.ok and result.path:
                kept.append(result.path)
            else:
                dropped.append(result.reason or f"{ref.name or '附件'}：没法再用这一份")
        if kept:
            added = self.add_attachments(kept)
            if len(added) != len(kept):
                dropped.extend(
                    f"{Path(path).name}：挂不回来（见状态行的原因）"
                    for path in kept[len(added):])
        notes = []
        if dropped:
            notes.append(
                "草稿里的这些附件没法恢复，已经去掉：\n"
                + "\n".join(f"· {reason}" for reason in dropped)
                + "\n需要的话重新附上它们再发。")
        if draft.truncated:
            # 保存那一刻就因为太长被截过：重开的人只看到半份，必须知道为什么。
            notes.append(
                f"这份草稿太长，当时只保存了前 {len(draft.text)} 个字（后面的没能留下）。")
        if notes:
            self._show_draft_problem("\n".join(notes))
        if not dropped:
            # 输入区此刻与盘上那份**一模一样**（没有丢附件）：记下签名，下次到点不必再写。
            # 有附件被丢时故意不记——下次到点会照实重写，把"这个附件已经不在草稿里"落定，
            # 用户就不会每次切回来都被同一条提示再说一遍。
            self._draft_sig = (store.session_id,) + self._composer_state()
        self._report_leftover_draft_problem()

    def _report_leftover_draft_problem(self) -> None:
        """上一条会话的草稿**没存下来**：这事换了一条会话仍然成立，必须接着说。

        `_load_session` 会撤掉上一条会话的提示（那是别人的事实），而"这台机器现在
        存不了草稿"不是哪条会话的事实——撤掉它等于把刚刚丢掉的字彻底咽下去。
        A6：它现在和别的问题**并排**显示（一行多条事实），不再因为"屏上已经有一条
        提示"就整句咽掉。
        """
        if not self._draft_problem:
            return
        message, detail = terminal_report.draft_failed_leftover_text(self._draft_problem)
        self._show_draft_problem(message, detail=detail)

    def _detach_composer(self) -> None:
        """换会话/恢复草稿前清场：文字 + 附件芯片都摘掉。

        与 `clear_attachments()` 只差一件事：**不回收**粘贴产生的临时文件。刚存下的
        那份草稿还引用着它们，用户切回来时 `resolve` 要靠它确认"还是原来那份"；
        发送成功那条路仍然走 `clear_attachments()`（那份草稿已经作废，该收就收）。
        残留的临时文件由附件链既有的按年龄懒清扫收走。
        """
        if self.input_text():
            self.set_input_text("")
        if not self.attachment_paths:
            return
        self.attachments.attachment_paths.clear()
        self.attachments.refresh()
        self.attachments.changed.emit()
