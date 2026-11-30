# -*- coding: utf-8 -*-
"""状态行：那枚「重试」+ 这一刻该写什么。重试把"写着可重试、其实点不动"变成真的能点
（D3.3 第 2/3 条）。

评审的两条原文（`d33-ui-review.md` 第二节 2、3）：

1. 失败态底栏那句「上一轮失败 · 可重试」**点不动**——用户注意力落在底栏，真按钮却藏在
   消息中间的动作行里；
2. stop 态没有任何"再试一次"的入口，连消息中间那枚也没有（卡片自己只在失败态显示重试）。

本模块只放状态行自己的事，理由是 `panel.py` 有行数预算守卫：新职责先拆进责任模块，骨架
只留钩子（`attach_state_action` 一行、`_set_state` 里的 `activity_state` 一处取用）。
两件事：① 状态行右端那枚「重试」；② "这一刻该在状态行上写什么"的措辞与长度规则
（`activity_state`——P1-3 缺口 1：投影算出的动作要上主界面，不是只进任务记录抽屉）。

四条纪律：

1. **只在真的能点时出现**。显隐由「状态行的态」+「上一句还在不在」两个事实共同决定：
   `retry_last_turn()` 忙时、没有上一句时都会直接拒绝，所以这两种情况按钮不许出场——
   出场却点不动，正是这次要消灭的那个毛病。
2. **措辞不进 UI 层**：失败与停下各一句，都在 `terminal_report`（词表唯一出处）。
   两条措辞不同是有理由的：失败是"这一轮没做成"，停下是"这一轮是你让停的"。
3. **不新开发送路径**：点下去走面板既有的唯一重试入口 `retry_last_turn`（带原附件、
   过附件闸门、与用户手打同一句话完全同一条路）。
4. **中性档一个动作位都不给**（W30-N07，2026-11-17）：第五终态
   `delivered_unverified` 的 `summary_kind` 就是中性档 `inconclusive`，而同一份投影里
   `can_retry=False`、`recovery_kind=""`（不给恢复卡）。修前这里照样按 kind 摆出一枚
   「再跑一次」——同一屏上"有重试按钮"与"这一轮没有失败"互相打脸，点下去还会在正常
   交付之后再跑一轮。判据是**这一档是不是失败**，不是"重不重跑得动"：`terminal_report`
   的 `NO_ACTION_KINDS` 是唯一出处，措辞为空串 = 这里不出现控件。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton, QSizePolicy


def with_top_up(state_text: str, granted) -> str:
    """把「本轮已追加 1 次：+N 请求」接在状态行结论后面（D3）。

    为什么这一句必须写在状态行上：追加是一次**资源**决定，用户点完必须马上能在同一行
    看到"追加了多少"，否则下一轮再耗尽时他没法判断要不要再来一次。措辞只有一处出处
    （`budget_top_up.granted_line`），这里只负责拼接与空值：没追加过就是原样返回，
    一个字都不加——空实现不许冒出「已追加 0 次」这种话。
    """
    from . import budget_top_up as top_up_mod

    line = str(state_text or "")
    fact = top_up_mod.granted_line(granted)
    if not fact:
        return line
    return f"{line} · {fact}" if line else fact


def activity_state(note: str) -> tuple[str, str]:
    """投影的 `note` → （状态行那句, 悬停全文）；空串 = 这一刻没有具体动作。

    为什么本模块收这一条：状态行的"写字"规则（写什么、多长、全文去哪）只有一处出处，
    `panel._set_state` 与 Harness 接线层（`harness_lane`）都往这里取，免得同一行文字在
    两条引擎上各有一套长度口径。

    长度沿用账本与底部状态行同一条（`plan.clip_detail_item`，24 字）：一条长路径铺在
    状态行上会把右端的「重试」顶出视野；截断时全文进 tooltip——一行装不下不等于可以丢。
    """
    from . import plan as plan_mod

    text = " ".join(str(note or "").split())
    if not text:
        return "", ""
    shown, cut = plan_mod.clip_detail_item(text)
    return shown, (text if cut else "")


#: 「等你回答」那一格的悬停解释（状态行只放得下一句，能做什么放这里）。
WAITING_ANSWER_TOOLTIP = (
    "这一轮不是卡住了：助手问了一个只有你能回答的问题。"
    "点卡上的选项，或直接在下面输入框回答；点停止键就结束这一轮。")


def waiting_answer_state(seconds, default_answer: str = "") -> tuple[str, str]:
    """「等你回答」那一句 →（状态行文字, 悬停全文）。

    秒数**只写这一问自己声明过的截止时间**：拿不到（`None` / `0` / 读不懂）就只说
    「等你回答」。修前这里会拼出「等你回答 · 最多 0 秒」——一个不存在的期限，比不说
    更糟（用户会以为马上就到点，然后发现它一直等下去）。

    `default_answer`：这一问**声明的预定答案**（有就写进这一行；空着不写——不编）。
    同一件事在卡上已经说过一遍，状态行与卡不许各说一套（2026-11-21）。

    为什么这一句不由投影说：提问不在投影里（`harness_lane.watch_questions` 的说明），
    投影只看得见 `user.ask` 这个工具在跑，它不知道"在等谁、等到什么时候"。
    """
    try:
        left = float(seconds or 0.0)
    except (TypeError, ValueError):
        left = 0.0
    text = f"等你回答 · 最多 {left:.0f} 秒" if left > 0 else "等你回答"
    preset = str(default_answer or "").strip()
    if preset:
        # 状态行是一行窄格：长句会被折成三行、把卡片挤歪（渲染自查抓到过）。
        # 所以这里只说"多久之后按默认继续"，**默认答案原文进提示**，卡片上那句也照留。
        if left > 0:
            text = f"等你回答 · {left:.0f} 秒后按默认继续"
        else:
            text = "等你回答 · 按默认继续"
        detail = f"未回答时按「{preset}」继续。"
        return text, WAITING_ANSWER_TOOLTIP + " " + detail
    return text, WAITING_ANSWER_TOOLTIP


class StateAction(QPushButton):
    """状态行里的「重试」：失败 / 停下两个终态出现，点下去重发上一句。"""

    def __init__(self, parent=None, *, on_retry=None, can_retry=None) -> None:
        super().__init__("", parent)
        self.setObjectName("assistant-state-action")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoDefault(False)
        self.setDefault(False)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._on_retry = on_retry if callable(on_retry) else None
        self._can_retry = can_retry if callable(can_retry) else None
        if self._on_retry is not None:
            self.clicked.connect(lambda *_a: self._on_retry())
        self.hide()

    def text_for(self, kind: str) -> str:
        """这个态该写哪一句（空串 = 这个态不给重试入口）。词表在 `terminal_report`。"""
        from . import terminal_report

        return terminal_report.retry_action_text(kind)

    def sync(self, kind: str) -> None:
        """按状态行当前这一态刷一次（`_set_state` 是唯一调用点）。

        中性档（`terminal_report.NO_ACTION_KINDS`）在 `retry_action_text` 里就没有措辞，
        所以这里连"有没有上一句"都不问：既是省一次气泡扫描，也是让"不给"发生在措辞
        那一层（唯一出处），而不是在 UI 层再判一次"这一档算不算失败"。
        """
        from . import terminal_report

        text = self.text_for(kind)
        neutral = str(kind or "") in terminal_report.NO_ACTION_KINDS
        # 只在真的能重试时才问"有没有上一句"：这条探针要扫一遍气泡，别让每个态都付。
        available = bool(text) and not neutral and (
            self._can_retry is None or bool(self._can_retry()))
        self.setText(text)
        self.setToolTip(terminal_report.retry_action_detail(kind) if available else "")
        self.setAccessibleName(text)
        self.setVisible(available)


def hug_text(label) -> None:
    """状态文字**只占自己的宽度**：余量交给行里的弹性，重试因此紧跟在文字后面（B4）。

    改前实测（940×680 / 1200×800）：文字右边缘 → 重试左边缘 = **461px / 555px** ——
    那一格 label 吃着 `addWidget(..., 1)` 把整行余量都拿走，重试被顶到行最右端。

    这里**不**写死一个像素上限：上限写死就把长失败原因挤成一小截窄条，而同一条验收的
    另一半是"长原因仍然整行换行"。改由布局自己算这个上限——一行里先给圆点、再给重试
    与尾部的只读事实，**剩下的**才是文字的上限（`Preferred` 策略下 label 不再吃余量，
    余量归那条弹性）。于是短文案贴身、长文案铺满一整行，两种在同一套算术下都成立。
    """
    label.setSizePolicy(
        QSizePolicy.Policy.Preferred, label.sizePolicy().verticalPolicy())


def fit_state_text(label) -> None:
    """短文案贴身、长文案铺成一整行 —— `hug_text` 只做到了前一半。

    `hug_text` 把策略设成 `Preferred` 就到此为止，可 `Preferred` 在容量上等于 sizeHint，
    而 `QLabel` 开了 `wordWrap` 之后 sizeHint 的宽度是 Qt 的启发式估算：长句会塌成一两百
    像素的窄条。真渲染实测：`连接中断，执行结果尚／未确认` 断在词中间，同一行右侧还空着
    约 600px；`这一条回执认不出来……` 折成四行、行高从 17px 涨到 68px。

    真正的旋钮是**策略 + 最大宽度**，两者都要，缺一个都不成立。上限不需要猜：就取
    "这段文字单行需要多宽"。
    - 单行装得下 → 上限就是单行宽，label 到头被截住，重试紧跟文字（`hug_text` 要的）；
    - 单行装不下 → 上限远大于可用宽度，label 拿满可用宽度并换行（`hug_text` 承诺的另一半）。
    策略必须是 `Expanding`：`Preferred` 的容量等于 sizeHint，而 `wordWrap` 的 `QLabel`
    sizeHint 宽度是启发式估算，会塌成一两百像素的窄条（实测 940 宽的行里只拿到 176px）。
    `Expanding` 让 label 主动去吃余量，再由上面那条上限刹住，余下的才归行尾弹性。
    """
    fm = label.fontMetrics()
    widest = 0
    for line in str(label.text()).splitlines() or [""]:
        widest = max(widest, fm.horizontalAdvance(line))
    # +2：抗字形舍入，否则末尾那个字可能被自己的上限切掉半像素。
    label.setMaximumWidth(widest + 2)
    label.setSizePolicy(
        QSizePolicy.Policy.Expanding, label.sizePolicy().verticalPolicy())


def attach_state_action(layout, panel, *, label=None) -> StateAction:
    """把「重试」放进状态行并接好线，返回那一枚控件。

    为什么是工厂而不是让面板自己 new：`panel.py` 有行数预算守卫，接线细节（回调、可点的
    探针、行内对齐）属于本模块；面板骨架只留一行钩子。入参按**鸭子类型**取面板的两个
    既有接缝（`retry_last_turn` / `last_user_text`），与 `chrome.fit_header_title(panel)`
    同一条做法。

    `label` 给的是同一行里的状态文字控件（可省）：给了就把它的宽度策略调成"只占自己"，
    否则「重试」会隔着 400 多像素的空白贴在行右端（B4）。
    """
    if label is not None:
        hug_text(label)
    action = StateAction(
        layout.parentWidget(),
        on_retry=panel.retry_last_turn,
        can_retry=lambda: bool(panel.last_user_text()))
    layout.addWidget(action, 0, Qt.AlignmentFlag.AlignVCenter)
    return action
