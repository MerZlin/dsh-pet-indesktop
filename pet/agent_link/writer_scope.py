# -*- coding: utf-8 -*-
"""桥写者归属（多 DSH 实例分区）：一条记录属于哪个写者、映射表怎么压回容量。

两个纯函数，零状态、零 I/O、不碰 tailer：

- :func:`record_owner` 从记录的信封字段（新桥自己的 boot UUID）或摄入游标里的
  文件身份推出写者归属；
- :func:`_evict_inactive_owner_files` 把「写者 → 最近写盘文件」映射压回容量，
  **只淘汰非活跃写者**。

它们与 tail 器只是位置邻近：归属只读游标元组的 ``(路径, 文件身份)`` 两项，淘汰
只操作传入的映射表，没有共享字段，所以不跟着 :mod:`pet.agent_link.tailers` 走。
"""

from __future__ import annotations

from collections import OrderedDict


#: 桥接插件在唯一写盘出口（index.js ``writeRecord``）盖的**信封**字段：本次插件
#: 启动生成的 UUID。它是插件自己的信封，不是 DSH 字段——桌宠也不拿它冒充上游协议。
_BRIDGE_INSTANCE_FIELD = "inst"
#: 摄入侧把推出来的写者归属写回记录用的**内部标注**键（下划线前缀 = 我们自己的
#: 摄入标注，不进任何持久化、不进对话模板）。生命周期记录与 typed state 都靠它按
#: 写者过滤；缺失（直调/非摄入路径）时下游按"不知道归属"保守处理。
_BRIDGE_OWNER_KEY = "_scope"


def record_owner(record: dict, cursor: tuple | None = None) -> str | None:
    """这条桥接记录属于哪个写者（多 DSH 实例分区）；给不出归属时返回 None。

    - **新桥**（有插件 boot UUID ``inst``）→ ``inst:<uuid>``；
    - **旧桥**（无 ``inst``）→ ``file:<路径>:<文件身份>``，文件身份取摄入游标里的
      那个（Win: ino+ctime_ns / POSIX: dev+ino）。**不单用 pid**：pid 会被系统
      复用，同一路径、同一 pid 重启后的新写者是另一个写者；同一路径被轮转/替换
      （bridge 超限 rename）后文件身份也变——这正是游标里那个身份存在的理由；
    - 两者都没有（无游标：直调、非 tail 路径）→ None，调用方按"归属未知"处理。
    """
    if isinstance(record, dict):
        inst = str(record.get(_BRIDGE_INSTANCE_FIELD) or "").strip()
        if inst:
            return f"inst:{inst}"
    if cursor is None:
        return None
    try:
        path_key = str(cursor[0])
        file_id = cursor[1]
    except (IndexError, TypeError):
        return None
    return f"file:{path_key}:{file_id}"


def _evict_inactive_owner_files(owner_files: OrderedDict[str, str], active: set[str],
                                *, max_entries: int) -> list[str]:
    """把「写者 → 最近一次写盘文件」映射压回容量内，返回被淘汰的 owner（纯函数）。

    **只淘汰非活跃写者，从最老的开始**。为什么不能按插入次序 FIFO 直接淘汰最老的
    （旧实现）：这张表是活跃写者存活探活的**唯一** pid 来源
    （:meth:`DshMonitor._maybe_probe_dead_writers` 的候选必须"写者还在表里"），而
    插件每重载一次就是一个新 boot UUID = 一个新写者（被收敛器拒接状态分片的写者照样
    在这里登记映射）。FIFO 会把**正忙 / 正等用户输入**的写者的映射挤掉：那条写者的
    进程死掉后没有 pid 可探，忙态与待处理交互永远留在桌宠里（永远忙、气泡撤不掉）。

    淘汰是可逆的：被淘汰的写者下次写盘会重新登记。全部条目都活跃时**不淘汰**——
    宁可让表暂时超容量，也不丢活跃写者的探活线索；活跃写者数被收敛器的 scope 注册表
    上界钉死（``dsh_state.SCOPE_REGISTRY_MAX``），所以表的实际上界是
    ``max(max_entries, 活跃写者数)``。
    """
    evicted: list[str] = []
    if len(owner_files) <= max_entries:
        return evicted
    for key in [k for k in owner_files if k not in active]:
        if len(owner_files) <= max_entries:
            break
        owner_files.pop(key, None)
        evicted.append(key)
    return evicted
