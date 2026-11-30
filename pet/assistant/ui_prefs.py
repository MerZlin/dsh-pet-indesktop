# -*- coding: utf-8 -*-
"""三件**对话界面偏好**的唯一读写点：步骤折叠密度、忙时发送行为、步骤展开态。

为什么要有这个模块：三件事各有两三个读者——`cards`（卡片窗口与输入区提示）、
`panel`（忙时那一档按哪个动作走）、设置页（回显与写入）——各读一遍配置就会出现
「设置页说宽松、卡片还按 8 行裁」这种自相矛盾。所以档位表、默认值和**文案里那个
行数**都只有这里一份字面量：`cards.DEFAULT_STEP_LINES` 是默认档的别名，设置页下拉的
「N 行」也从 `STEP_DENSITY_LINES` 拼出来。

本模块零 Qt：只回答"这份配置下是哪一档"，以及"把用户选的那一档记进配置"。写盘分两条
路：设置页那两个下拉仍走调用方的既有路径（`save_local_values`）；「点一下就记」的
展开态偏好（步骤 / 思考）走本模块的 `persist_bool` —— 那两份实现原先是逐句手抄的
`config.set` + `save()`，这里只留一份（`harness_session.set_reasoning_preference`
也从它走）。

三条口径：

1. **出厂值 = 引入它们之前的行为**。标准档 8 行是 `cards` 用了几年的窗口，忙时排队是
   W9-UX §4 的既定口径（用户原话：「我倾向 kimicode+workbuddy 这种」）。所以"从未设置"
   与"升级前"逐字一致，不需要迁移，也不许借"可配置"去改默认。
2. **脏值按默认收口**，不抛异常：配置被手改成 `"dense"` 这类不认识的取值时按标准档
   显示，设置页回显的也是标准档——不静默造出第四档，也不让界面和卡片各说一套。
3. **每个键都要在 `Config.reload()` 的白名单里**（`pet/config.py`），否则写盘却读不
   回来：重启后回落默认，用户以为自己设过。这条与 `assistant_harness_args` 当年的
   教训是同一条（白名单缺键 = 死开关）。
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 步骤折叠密度
#: 折叠时展示的步骤行窗口（`cards.StepBar` 的展示窗口）。键名与取值都是稳定字符串：
#: 配置、设置页、报告都按它检索。
STEP_DENSITY_KEY = "assistant_step_density"
#: 三档的取值，顺序 = 设置页下拉的展示顺序（紧凑 / 标准 / 宽松）。`settings_copy` 那一
#: 份标签与它逐位对齐，`tests/test_assistant_chat_prefs.py` 钉着"位次一致"。
DENSITY_COMPACT = "compact"
DENSITY_STANDARD = "standard"
DENSITY_ROOMY = "roomy"
STEP_DENSITY_MODES = (DENSITY_COMPACT, DENSITY_STANDARD, DENSITY_ROOMY)
#: 档位 → 行窗口。**行数只有这一处字面量**：卡片默认值、设置页文案都从它派生。
STEP_DENSITY_LINES = {DENSITY_COMPACT: 4, DENSITY_STANDARD: 8, DENSITY_ROOMY: 14}
#: 出厂档：标准 = 8 行（`cards.DEFAULT_STEP_LINES` 就是它的别名，观感一点没变）。
STEP_DENSITY_DEFAULT = DENSITY_STANDARD


def step_density(config) -> str:
    """这份配置下的密度档位（未设置 / 脏值 → 出厂档）。"""
    raw = str(_get(config, STEP_DENSITY_KEY, STEP_DENSITY_DEFAULT) or "").strip()
    return raw if raw in STEP_DENSITY_LINES else STEP_DENSITY_DEFAULT


def step_density_lines(config) -> int:
    """折叠时留几行步骤（`cards.StepBar` 每造一张卡读一次）。"""
    return int(STEP_DENSITY_LINES[step_density(config)])


# ---------------------------------------------------------------- 忙时发送行为
#: 回合进行中按 Enter 的那一档。默认**排队**：插话是一种打断，只有用户点名要它时才是
#: 他的意图（W9-UX §4 / `turn_queue` 的模块文档）。Kimi Code 1.4.0 把默认改成了立即
#: Steer，那是反方向——我们只借它的可配置性，不借它的默认值。
BUSY_SEND_KEY = "assistant_busy_send"
BUSY_QUEUE = "queue"
BUSY_STEER = "steer"
BUSY_SEND_MODES = (BUSY_QUEUE, BUSY_STEER)
BUSY_SEND_DEFAULT = BUSY_QUEUE


def busy_send_mode(config) -> str:
    """忙时按 Enter 走哪一档（未设置 / 脏值 → 出厂档 = 排队）。"""
    raw = str(_get(config, BUSY_SEND_KEY, BUSY_SEND_DEFAULT) or "").strip()
    return raw if raw in BUSY_SEND_MODES else BUSY_SEND_DEFAULT


def busy_send_steers(config) -> bool:
    """忙时按 Enter 是**立即插话**吗（False = 排队，出厂那一档）。

    调用点三处，读的都是它：`panel.send_message`（Enter 的实际动作）、
    `cards.composer_hint` / `cards.composer_send_tooltip`（提示语与悬停说明）、
    `queue_strip` 那条 `Ctrl+Enter`（它走**另一档**）。判据只有这一份，所以
    「设置说插话、提示还写排队」这种自相矛盾不可能只出现在其中一处。
    """
    return busy_send_mode(config) == BUSY_STEER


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
# 上面三节只声明"这个键是哪一档、坏值怎么收口"，真正碰配置的只有下面这两个函数。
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
