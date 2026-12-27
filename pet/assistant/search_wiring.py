# -*- coding: utf-8 -*-
"""会话全文检索的**接线层**：结果区、检索器、控制器、续读与「你的操作」留痕。

为什么单独一层：`panel.py` 有 one-way-down 行数预算（4.5.0 C 线），检索这组职责
（侧栏结果区 + 懒建检索器 + worker 控制器 + 续读游标 + 回执）本来就不属于面板骨架。
面板通过 mixin 拿到**同一份方法名**，调用点与信号接线一字未改。

三条边界：
* **结果区在侧栏会话列表下面**（`sidebar.attach_search_results`），空查询自己收起；
* **查询在 worker 上跑**（`search_ui.SessionSearchController`），这里只做令牌/显隐；
* **续读是同一查询的下一页**（内核给的游标），不是再搜一遍；游标与查询对不上就不发。
"""

from __future__ import annotations

from . import heavy_imports
from .cards import ROLE_ASSISTANT, ROLE_USER

#: 内核（Qt-free）与界面件都在"用户第一次在搜索框里打字/建结果区"时才真的 import。
session_search_mod = heavy_imports.lazy_module("pet.assistant.session_search")
search_ui_mod = heavy_imports.lazy_module("pet.assistant.search_ui")


class SearchWiringMixin:
    """面板的检索接线：状态、信号、懒建检索器、续读与用户操作回执。"""

    def build_search_results(self) -> None:
        """建结果区并初始化本层状态（懒 import 的界面件在这一步才落地）。"""
        self._session_searcher = None
        self._search_controller = None
        #: 最近一次**完整**的检索报告（测试与探针读它；None = 还没有过）。
        self._search_report = None
        #: 这一份报告是「继续显示」的下一页（结果区按它决定追加还是重画）。
        self._search_appending = False
        #: 用户按过回车的那一次检索：报告回来时在对话里留一条「你的操作」。
        self._search_receipt_pending = False
        self.fulltext_results = search_ui_mod.SessionSearchResults(
            self.sidebar, open_hit=self._on_search_hit_activated,
            research=self._research_current_query,
            open_session=self._open_search_hit_session,
            load_more=self._on_search_more)
        self.sidebar.attach_search_results(self.fulltext_results)

    def wire_search(self) -> None:
        """搜索框的两条信号：打字（去抖全文查询）与回车（显式检索 + 留痕）。"""
        self.session_search.setToolTip(
            "搜索正文与对话记录；回车立即检索，并在对话里留一条操作记录")
        self.session_search.textChanged.connect(self._on_session_query_changed)
        self.session_search.returnPressed.connect(self._on_session_search_submitted)

    # ---- 搜索 ------------------------------------------------------------
    def _on_session_query_changed(self, _text: str) -> None:
        """搜索：**先**过滤列表（同步、零成本），**再**把全文查询交给 worker。

        两件事是分开的，理由写在 `_build_history_page` 那一段：标题/首条消息命中是
        免费的，正文命中要等一次可取消的后台查询。旧行为（只用标题过滤）一个字没改
        ——`_rebuild_session_rows()` 照旧在同一个位置被调。
        """
        self._search_appending = False
        self._rebuild_session_rows()
        self._start_session_search(self.session_query())

    def _on_session_search_submitted(self) -> None:
        """回车 = 显式检索：立刻查（跳过去抖），报告回来时留一条「你的操作」。

        留痕**不在这里**写：这一下只是"用户按了回车"，命中条数还没到；等完整报告回来
        再写，条数才是真的（`_on_search_ready`）。空查询什么都不做。
        """
        text = str(self.session_query() or "")
        if not text.strip():
            return
        self._search_appending = False
        self._search_receipt_pending = True
        results = self.search_results()
        if results is not None:
            results.show_searching()
        self._ensure_search_controller().run_now(text)

    def _on_search_more(self, query: str, cursor: str) -> bool:
        """「继续显示」：拿上一页报告的游标续读**同一次查询**的下一页。

        不重搜（那是另一条路，且会换一批行）、不改查询词：游标与查询对不上就什么都不
        做，让结果区留在原地。返回是否真的派了这一次续读。
        """
        report = self._search_report
        if not report or not cursor:
            return False
        if str(getattr(report, "query", "")) != str(query or ""):
            return False
        results = self.search_results()
        if results is not None:
            results.show_more_pending()
        self._search_appending = True
        return self._ensure_search_controller().run_now(report.query, cursor=cursor)

    def search_results(self):
        """全文检索结果区（只读：测试、探针与截图脚本读它）。"""
        return getattr(self, "fulltext_results", None)

    def search_report(self):
        """最近一次**完整**的检索报告（None = 还没有过；取消/失败都不留半张表）。"""
        return self._search_report

    def search_controller(self):
        """检索控制器（懒建；还没搜过就是 None——"没有查询 = 没有 worker"）。"""
        return self._search_controller

    def set_session_searcher(self, searcher) -> None:
        """注入一个检索器（测试与探针的接缝：生产路径由 `_session_searcher_for_use` 建）。"""
        self._session_searcher = searcher

    def _session_searcher_for_use(self):
        """本面板**唯一**的检索器（懒建；每次重建 = 每次付一遍冷态解析）。

        角色档（排序第 5 级）在这里注入：`cards.py` 那两个角色常量是唯一来源，
        内核不写字符串（它必须 import 零 Qt）。
        """
        if self._session_searcher is None:
            from . import harness_search
            from . import harness_session as harness_session_mod

            engine_enabled = (harness_session_mod.engine_mode(self.config)
                              != harness_session_mod.ENGINE_OFF)
            self._session_searcher = session_search_mod.SessionSearcher.for_config(
                self.config,
                role_priority={ROLE_USER: 3, ROLE_ASSISTANT: 2},
                extra_provider=harness_search.SearchSource(self.config)
                if engine_enabled else None,
            )
        return self._session_searcher

    def _ensure_search_controller(self):
        if self._search_controller is None:
            self._search_controller = search_ui_mod.SessionSearchController(
                self._session_searcher_for_use, self)
            self._search_controller.ready.connect(self._on_search_ready)
            self._search_controller.failed.connect(self._on_search_failed)
            # 冷态成本（解析会话正文）先付在 worker 上：第一次查询就只剩热态开销。
            self._search_controller.warm()
        return self._search_controller

    def _start_session_search(self, text) -> None:
        """查询非空 → 起一次（去抖 + 可取消）；空 → 取消在途查询并收起结果区。"""
        results = self.search_results()
        if results is None:
            return
        if not str(text or "").strip():
            controller = self._search_controller
            if controller is not None:
                controller.cancel()      # 取消不发布任何结果
            self._search_report = None
            results.clear_results()
            return
        self._ensure_search_controller().query(str(text))
        results.show_searching()

    def _on_search_ready(self, report) -> None:
        """一份**完整**报告到了（GUI 线程；迟到结果已经被控制器按令牌丢掉）。"""
        self._search_report = report
        append, self._search_appending = self._search_appending, False
        receipt, self._search_receipt_pending = self._search_receipt_pending, False
        results = self.search_results()
        if results is None:
            return
        results.apply_report(
            report, titles_matched=bool(self._visible_session_metas()), append=append)
        if receipt and not append:
            # 显式检索的那一下：一条「你的操作」留痕（StepBar，不是消息、不是工具调用）。
            search_ui_mod.record_search_receipt(self, report)
        # 结果区换了内容，那行「找到 N 条」也要按同一份事实重算一次
        self._sync_search_count(len(self._visible_session_metas()))

    def _on_search_failed(self, text: str) -> None:
        """失败：一句人话（带异常类型名）。面板照常可用，列表照旧按标题过滤。"""
        append, self._search_appending = self._search_appending, False
        self._search_receipt_pending = False
        self._search_report = None if not append else self._search_report
        results = self.search_results()
        if results is None:
            return
        if append:
            # 续读失败不动上一页：行留在屏上，只在脚下说这一页没读到。
            results.show_more_error(text)
        else:
            results.show_error(text)
        self._sync_search_count(len(self._visible_session_metas()))

    def _on_search_hit_activated(self, session_id: str, message_index: int, message_id: str):
        return search_ui_mod.open_hit(self, session_id, message_index, message_id)

    def _research_current_query(self) -> bool:
        """「重新搜索当前关键词」：按现在输入框里那几个字**立刻**再搜一遍。

        跳过去抖（用户按的是一个显式动作，不是在打字）；结果区当场回到「正在搜正文…」，
        旧的那批失效命中不再留在屏上。
        """
        text = str(self.session_query() or "")
        if not text.strip():
            return False
        self._start_session_search(text)
        return self._ensure_search_controller().run_now(text)

    def _open_search_hit_session(self, session_id: str) -> bool:
        """「只打开该会话」：打开那条会话，**不带上**已经失效的那条消息锚点。"""
        return search_ui_mod.open_hit(
            self, session_id, 0, "", only_session=True) is True

    def open_search_hit(self, session_id: str, message_index: int = 0, *,
                        message_id: str = "") -> bool:
        """打开一条命中所在的会话（并尽量把那条消息滚进视野）。

        Harness 以 lane 的打开回执为准，本地会话仍核对 `current_session_id()`。
        """
        return self._on_search_hit_activated(session_id, message_index, message_id) is True


__all__ = ["SearchWiringMixin"]
