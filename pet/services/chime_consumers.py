# -*- coding: utf-8 -*-
"""进程级音频通道的**使用者登记**（4.5.0 C 线；``pet/services/voice.py`` 的词汇表）。

``VoiceChimeService`` 是进程级共享资产：报时、节日语音、点击自言自语朗读、抽签
语音、待办播报、助手回复朗读共用一套合成与播放。由此有两个问题，而两个答案都
不在通道里：

1. 「通道该不该存在」＝ 上面六个使用者「要不要念」的**并集**；
2. 「报时到点这一分钟要不要让位」——只有节日提醒知道。

拆分前（``pet/app.py`` 的 ``AppShell``）这两处是**反向读**：通道判据
``_chime_wanted`` 逐个点名 ``_festival_speak_wanted`` / ``_divination_speak_wanted``
/ ``_todo_speak_wanted``，让位钩子直接摸 ``festival_service``。于是通道模块知道了
另外三个族的私有方法名与字段名——改其中一个族的判据就得回来改通道，而通道本身
并不需要知道这些。

这里把方向翻过来：**谁提供判据，谁在自己的模块里登记**，通道只执行聚合规则
（并集 / 单钩子）。登记是**类级事实**（``AppShell`` MRO 上的类属性），不依赖
``assemble_*`` 的调用顺序——``assemble_voice`` 早于 ``assemble_festival``，那一刻
就会问一次通道判据，运行期注册会漏掉这一次。求值仍然是**同步、现场**的：每次
判据调用都重新问各使用者，"保存设置后立刻收敛"的语义一字未改——本模块只换了
「谁被问」的登记方式，没有把任何一次判据变成排队或缓存。

两个登记项（都写在提供判据的那一族的装配类上，见
``pet/services/{voice,festival,divination,todo}.py``）：

``CHIME_SPEAK_PREDICATES``
    ``((求值次序, 谓词方法名), ...)``。不写 = 本族不参与并集。次序与拆分前
    ``_chime_wanted`` 的 ``or`` 链逐位一致（依次 20 / 30 / 40 / 50 / 60，报时自带
    开关在链首）。布尔并集虽然可交换，但**求值顺序不是自由变量**：谓词抛异常时
    的传播次序、以及"某一次配置读取失败发生在谁之后"都属于可观测行为，所以次序
    显式登记，不吃 MRO 顺序的运气。

``CHIME_YIELD_HOOK``
    ``"方法名"``：报时到点前问「本分钟让不让位」的唯一实现。全进程只应有一个
    （同一分钟只让给一个人说话）；万一多处登记，按 MRO 取第一个。
"""
from __future__ import annotations

SPEAK_PREDICATES_ATTR = "CHIME_SPEAK_PREDICATES"
YIELD_HOOK_ATTR = "CHIME_YIELD_HOOK"


def speak_predicates(host) -> list:
    """按登记次序返回 ``host`` 上的「要不要念」谓词（bound callable 列表）。

    只认**自己声明过**的类（读 ``__dict__``，不吃继承来的同名属性）：``AppShell``
    这类多基类宿主上，普通 ``getattr`` 会解析到第一个基类的声明，令其它族的登记
    看不见。同一 ``(次序, 方法名)`` 只取一次——MRO 上重复出现同一个装配类
    （测试子类）时不会把同一条判据问两遍。
    """
    seen = set()
    ordered = []
    for cls in type(host).__mro__:
        for order, name in cls.__dict__.get(SPEAK_PREDICATES_ATTR, ()):
            key = (order, name)
            if key in seen:
                continue
            seen.add(key)
            ordered.append((order, name))
    ordered.sort(key=lambda entry: entry[0])
    return [getattr(host, name) for _order, name in ordered]


def yield_hook(host):
    """返回让位钩子（bound callable）；没有任何登记时返回 ``None``。

    ``None`` 是通道既有的"不让位"语义（``VoiceChimeService`` 用
    ``getattr`` + ``callable`` 取钩子），所以这里不造一个恒 False 的空钩子。
    """
    for cls in type(host).__mro__:
        name = cls.__dict__.get(YIELD_HOOK_ATTR)
        if name:
            return getattr(host, name)
    return None
