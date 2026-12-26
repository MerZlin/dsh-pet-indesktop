# -*- coding: utf-8 -*-
"""助手对话界面的两件**偏好**与一件**产品固定值**的唯一读写点。

- **步骤折叠密度**（固定值，不是偏好）：折叠时只展示最近 `STEP_LINES` 行。2026-11-30
  的设置瘦身把三档下拉删掉了——几行的工具进度是过程噪音，占掉的是用户真正要读的答复，
  用户原话「像这种工具步骤显示几行就不要给用户看啊，这是我们的责任」。删行只是表面：
  运行的卡片也不再读配置（`cards` 直接取 `STEP_LINES`），键 `assistant_step_density`
  因此零读点，只作旧用户的兼容数据留在盘上（`pet/features.py` 的 `legacy_config_keys`）。
- **步骤展开态**（偏好）：用户亲手展开过工具步骤，下一轮重建的卡片仍然展开。

为什么要有这个模块：两件事各有两三个读者——`cards`（卡片的步骤条）、设置页（回显与
写入）、`harness_lane`（用户点一下就记）——各读一遍配置就会出现「设置页说宽松、卡片
还按 4 行裁」这种自相矛盾。写盘分两条路：设置页仍走调用方的既有路径
（`save_local_values`）；「点一下就记」的展开态偏好（步骤 / 思考）走本模块的
`persist_bool` —— 那两份实现原先是逐句手抄的 `config.set` + `save()`，这里只留一份
（`harness_session.set_reasoning_preference` 也从它走）。

一条口径：**每个键都要在 `Config.reload()` 的白名单里**（`pet/config.py`），否则写盘却
读不回来：重启后回落默认，用户以为自己设过。这条与 `assistant_harness_args` 当年的
教训是同一条（白名单缺键 = 死开关）。

2026-11-30 A5：**忙时发送行为不再是偏好**。用户原话「这个输入消息按回车就是排队，
ctrl+回车才是插队，不需要你再来什么选项了」——`Enter` 恒排队、`Ctrl+Enter` 恒插话，
那一档、它的配置键（`assistant_busy_send`）与设置页那一行一起删掉了。留成"读配置但
永远 false"的死开关比删掉更糟，所以判据落在 `panel.send_message` 与
`queue_strip._send_from_shortcut` 各自的**一个分支**上，不再经过这里。
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 步骤折叠密度
#: 折叠时展示的步骤行窗口（`cards.StepBar` 的展示窗口）。**产品固定值**：行数字面量只有
#: 这一处，`cards.DEFAULT_STEP_LINES` 是它的别名，所以"卡片留几行"没有第二次决策。
STEP_LINES = 4

# ---------------------------------------------------------------- 忙时发送行为
# 2026-11-30 A5：这一节整节删除（档位、配置键、读取函数）。忙时按 Enter 恒排队、
# `Ctrl+Enter` 恒插话，是产品口径不是偏好——见模块文档最后一段。

# ---------------------------------------------------------------- 步骤展开态
#: 用户亲手展开过工具步骤：下一轮重建的卡片仍然展开。与 `assistant_reasoning_expanded`
#: （思考面板）成对——**两处都记**，见 `cards.StepBar.expansion_preference`。
STEPS_EXPANDED_KEY = "assistant_steps_expanded"


def steps_expanded(config) -> bool:
    """折叠区要不要一上来就是展开的（默认**收起**：摘要行才是常态）。"""
    return bool(_get(config, STEPS_EXPANDED_KEY, False))


def set_steps_expanded(config, expanded) -> None:
    """记住用户对步骤折叠区的那一下。只写界面状态，不碰会话事实。"""
    persist_bool(config, STEPS_EXPANDED_KEY, expanded, "步骤展开偏好")


# ---------------------------------------------------------------- 机关：读一个键 / 落一个键
# 上面两节只声明"这个键是什么语义、缺省怎么收口"，真正碰配置的只有下面这两个函数。
def persist_bool(config, key, value, label) -> None:
    """把一个界面 bool 偏好**立刻**落盘（`config` 为 ``None`` 时什么都不做）。

    为什么写侧只有这一份：这类偏好是"用户点一下就记住、重启还在"，不走设置页那套草稿
    与 `save_local_values`，而是 `set` 完立刻 `save()`。步骤展开态与思考展开态
    （`harness_session.set_reasoning_preference`）是同一件事的两个键：两份手抄的
    try/set/save 只会漂成"一个记得住、一个记不住"，所以两条都从这里过。

    `label` 是日志那句人话的主语（"思考展开偏好保存失败…"）；写不进去只记一条 WARNING，
    本回合仍按用户刚选的那一档显示（`config.set` 已经改过内存里那份），点一下开关不该
    把这一轮弄坏。
    """
    if config is None:
        return
    try:
        config.set(key, bool(value))
        save = getattr(config, "save", None)
        if callable(save):
            save()
    except Exception:  # noqa: BLE001 - 偏好写不进去不该弄坏这一轮
        log.warning("%s保存失败（本回合仍按当前值显示）", label, exc_info=True)


def _get(config, key, default=None):
    """读一个键（`config` 可以是 ``None``：不传配置的构造路径按出厂值走）。"""
    if config is None:
        return default
    getter = getattr(config, "get", None)
    if not callable(getter):
        return default
    try:
        value = getter(key, default)
    except Exception:  # noqa: BLE001 - 配置读不出来按默认，界面不为它开天窗
        log.info("界面偏好 %s 读不出来（按默认显示）", key, exc_info=True)
        return default
    return default if value is None else value
