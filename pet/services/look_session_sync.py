# -*- coding: utf-8 -*-
"""识屏问答的「无聊天窗」兜底写盘（从 `pet/app.py` 拆出，骨架减负）。

**为什么拆**：`pet/app.py` 是 4.5.0 C 线的结构行预算骨架（预算 4988，拆分前实测
4987——只剩一行余量）。本次要给这段兜底的 `except` 补可定位信息（issue #379：
日志只有一句「同步识屏问答到会话记录失败」，那条 AttributeError 跟到
`PetInstance` 上就断了），按 `AGENTS.md` 的纪律「新职责先拆进对应职责模块」，
把**写盘这段职责**整体搬到 `services/`：`PetInstance` 只留「聊天窗对象在不在」
这个窗口级判断，会话存储的事归这里。

**为什么角色取 `config` 而不是壳上的 `_identity_config()`**（issue #379 / #366 /
#356 的根因，也是 PR #369 的 P0 结论）：`character` 是每宠键，而
``PetInstance.config`` 就是「该宠此刻真正在用的那份每宠路由视图」（主宠 =
`SlotRoutedConfig(..., 0)`、子宠 = `route_settings_config(...)`）。会话存储按
``instance_id`` 分目录，角色与会话目录必须同源于一份视图才自洽；壳上的
``_identity_config()`` 在 overlay 拓扑取主 sprite 的视图，拿来给子宠用会把主宠
的角色写进子宠的会话目录。**而且它本来就只存在于 `AppShell` 上**——搬进
`PetInstance` 的方法里调用它，聊天窗从未打开时必然 AttributeError。

**失败不抛**：答复已经冒泡给用户了，写盘失败只记 ERROR（带 traceback 与定位
字段），绝不逆流打断识屏链路。日志字段是本次新增的唯一行为变化：此前那句日志
没有槽位/角色/目录，运维只能看到「又失败了一次」。
"""

from __future__ import annotations

import logging

from .. import catalog

log = logging.getLogger(__name__)


def append_look_turn(config, user_text: str, reply: str) -> bool:
    """把一轮识屏问答写进本宠角色最新的会话（没有就新建）。

    ``config`` 是本宠的配置视图：``dir``/``instance_id`` 决定会话目录，
    ``character`` 决定会话归属的角色（两者同一份视图）。
    """
    # 定位字段先落到「没取到」：`config` 本身出问题时下面那句日志仍要能指路。
    instance_id = str(getattr(config, "instance_id", "") or "")
    character_id = "<未取到>"
    try:
        from ..chat.models import ChatMessage
        from ..chat.session_store import SessionStore

        store = SessionStore(config.dir, instance_id)
        character_id = str(config.get("character", catalog.DEFAULT_CHARACTER))
        session = store.latest(character_id)
        msgs = [ChatMessage("user", str(user_text)), ChatMessage("assistant", str(reply))]
        if session is not None:
            synced, _absorbed, accepted = store.append_messages_with_status(
                session, msgs, isolate_corrupt=False)
            return bool(synced is not None and accepted)
        settings = config.chat_settings()
        session = store.create(
            character_id,
            settings.active_provider,
            settings.default_system_prompt,
        )
        session.messages.extend(msgs)
        return store.save(session)
    except Exception:
        log.exception(
            "同步识屏问答到会话记录失败（instance=%r character=%r dir=%r）",
            instance_id, character_id, getattr(config, "dir", None),
        )
        return False
