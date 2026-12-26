# -*- coding: utf-8 -*-
"""设置控件库的分层实现。

``primitives``（基础控件，只依赖 Qt）/ ``popup``（弹层表面）/ ``shell``（声明式行与
页骨架）/ ``editors``（业务组合编辑器）。对外只有 ``pet.settings_widgets`` 一个兼容
导入面——它是纯 re-export，既有调用方不必改。
"""
