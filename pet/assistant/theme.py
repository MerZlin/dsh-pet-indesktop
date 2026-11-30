# -*- coding: utf-8 -*-
"""助手面板的视觉令牌（图标原生灰蓝 / 桌宠工作台，第四版）。

方向：**图标原生灰蓝**。色值从 `assets/icon-preview.png` 实际提取后收敛成一套
中性灰蓝：深墨蓝标题、灰蓝主操作、浅灰侧栏、白主区。不再用高饱和亮蓝，也不再把
每一轮回复包成工作单白卡。失败的淡红与警告的琥珀只承担语义，不做大面积装饰。

**图形色与文字色分家**：`FAIL` / `WARN` 只画图形，压在白/淡底上的文字一律用
`FAIL_TEXT` / `WARN_TEXT`。

一份真值落在两处，但只有一处是源：控件颜色写在 `assistant_styles.qss` 的 `__TOKEN__`
占位符里，由 :func:`stylesheet` 在打开面板时用本模块的 ``TOKENS`` 替换；自绘零件
（桌宠缩略图、建议行图标、步骤时间线、状态点）直接读本模块常量。

字体：**全部系统黑体**，禁止中文衬线。字号下限 12px（正文 14、辅助 12、标题 15、
空态标题 20）。数字列用等宽数字。

对比度：白字 / `PRIMARY` 6.21:1，白字 / `PRIMARY_DEEP` 8.26:1，`INK` / 白 12.01:1，
`INK_MUTED` / 白 4.97:1，`SUCCESS` / 白 5.20:1（这支绿与主色**不是同一个色相**，见
下面「用色规矩」）。
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 色板（v3 · 深海纸页）
#: v3 的 14 个语义令牌（亮色列）。旧名字保留为**兼容别名**，先映射到新值，
#: 让 QSS 与自绘零件立刻统一；调用点迁完后再删别名（见 P0 分两步）。
PAPER = "#FBFAF7"
SINK = "#F2F1ED"
FIELD = "#FFFFFF"
LINE = "#E3E0D9"
LINE_STRONG = "#CBC7BE"
INK = "#1E2739"
INK_2 = "#4A5568"
INK_3 = "#5F6775"
#: 第三档灰（元信息：记忆行的次行、只读事实行）。设置页重构前它是
#: `settings_visual.qss:69-72` 里的字面色，2026-11-21 收进令牌。
INK_4 = "#8A9099"

# ---------------------------------------------------------------- 设置页表面阶梯
#: 设置页那一族**近白**表面。2026-11-25 用户裁定：**全产品一套暖白**——设置页不再用
#: 另一套冷白（原 `#F7F8FA`），页面底就是对话页的 `PAPER`。裁定之前的样子是「换页就换
#: 白」：对话页 `#FBFAF7`（暖）、设置页 viewport `#F7F8FA`（冷），接缝是一条无描边的
#: 直角线，左侧导航留在暖的一侧、右侧内容在冷的一侧（第二轮 UI 评审 P0-1）。
#:
#: 四个令牌保留各自的名字（QSS 里按语义引用），值全部落在暖阶上、互相只差一两档，
#: 这样"页面底 / 悬停 / 选中 / 分隔"在同一块暖纸上仍然分层，但不再有两种白：
#:
#: * `SURFACE_PAGE`    —— 设置页的页面底（页内宿主、滚动槽位都跟着它），等于 `PAPER`；
#: * `SURFACE_HOVER`   —— 悬停洗色（导航项、折叠披露），**不是**选中；
#: * `SURFACE_SELECTED`—— 选中洗色（导航当前项、下拉选中行）；
#: * `SURFACE_RULE`    —— 组内那条淡分隔（危险区分隔带）。
SURFACE_PAGE = PAPER
SURFACE_HOVER = "#F5F4F0"
SURFACE_SELECTED = "#EDEBE4"
SURFACE_RULE = "#F0EEE8"
WATER = "#3D5192"
WATER_SOFT = "#E7EAF3"
DANGER = "#A33A34"
DANGER_SOFT = "#FBEDEA"
WARN = "#8A5D1E"
GILT = "#B08A46"

# ---------------------------------------------------------------- 旧名兼容别名
#: 画布（侧栏底色）→ v3 的 SINK；主区是 PAPER。
CANVAS = SINK
#: 侧栏 / 表面
SIDEBAR = SINK
SIDEBAR_SOFT = PAPER
SURFACE = PAPER
#: 主色（发送键、焦点环、用户气泡）与深一档（按下、可点文字）
PRIMARY = WATER
PRIMARY_DEEP = "#2F3F73"
#: 浅灰蓝（选中底、图标色块、光环）
PRIMARY_SOFT = WATER_SOFT
#: 正文 / 次级
INK_MUTED = INK_3

# ---------------------------------------------------------------- 描边
BORDER = LINE
BORDER_SOFT = LINE
BORDER_STRONG = LINE_STRONG
CARD_BORDER = LINE
#: 失败（唯一的红）：淡底 + 图形色。**文字不用它**，用 `FAIL_TEXT`。
FAIL = DANGER
FAIL_BG = DANGER_SOFT
#: 失败**文字**（原因行）：白底/淡红底上都 ≥5.25:1。
FAIL_TEXT = DANGER
#: 失败描边（只用于签，不参与卡片外轮廓）
FAIL_EDGE = "#E7C8C3"
#: 成功是**自己的一支绿**，不是主色（2026-11-25 状态色批）。
#:
#: 这里以前写的是 `SUCCESS = WATER`，还配了一句"完成：v3 用灰/水色，不再引入一支独立的
#: 绿"。那条决定已经被撤销，而且它就是用户那句"设置里混成一团、没有明确区分"的病根：
#: **"一切正常"与品牌蓝的普通元素在屏上完全同色**——状态行、步骤图形、凭据状态全部退化成
#: 同一团蓝。现在换成一支低饱和的绿，并补齐淡底与淡边框，与危险红、警告赭**三族同构**
#: （图形/文字色 + 淡底 + 淡边框，三族的角色一一对应）：
#:
#: * `SUCCESS      #2F7A55` —— 图形色 / 文字色。对比度（本文件 `contrast_ratio` 实算）：
#:   对纯白 `#FFFFFF` **5.20:1**、对对话页纸面 `SURFACE #FBFAF7` **4.99:1**、对侧栏
#:   `SINK #F2F1ED` **4.60:1**、对它自己的淡底 `SUCCESS_SOFT #EAF4EE` **4.63:1**
#:   ——一律 ≥4.5（文字准入线）。设置页页面底自 2026-11-25 起就是 `SURFACE`，不再单列一档。
#:   白字反过来压在这支绿上同样是 **5.20:1**（`StatusGlyph` 那个对勾就是白笔画）。
#: * `SUCCESS_SOFT #EAF4EE` —— 淡底（浓度与 `DANGER_SOFT` / `WARN_BG` 同一档）。
#: * `SUCCESS_EDGE #C3DECB` —— 淡边框（与 `FAIL_EDGE` / `WARN_EDGE` 同一角色：只描签与
#:   块边，不参与卡片外轮廓）。
#:
#: **为什么只在状态事实与小面积图形上用、不做大面积填充**：见下面「用色规矩」第 1 条。
SUCCESS = "#2F7A55"
SUCCESS_SOFT = "#EAF4EE"
SUCCESS_EDGE = "#C3DECB"
#: 旧名（`FAIL_BG` 那一族的命名法）：完成块的淡底，值就是 `SUCCESS_SOFT`。
SUCCESS_BG = SUCCESS_SOFT

# ---------------------------------------------------------------- 用色规矩（四类语义）
# 面板里只有四支语义色，一格状态只说一件事，四支**互不兼职**：
#
# 1. **成功绿 `SUCCESS`** —— 这一格**现在是好的**：连上了 / 密钥在 / 模型能看图 /
#    自动识别到了 / 任务完成。
#    **只用在这一格，不做大面积填充**：成功是常态，一整块绿底会把正文的边界吃掉、读起来
#    像一张"全部正常"的奖状；整面绿也比一行绿字更不像一条事实。所以它的落点只有三处：
#    状态事实那一小格的字（设置页状态行 `tone="ok"`、鱼群行的状态词、模型行的能力项）、
#    小面积图形（`status_glyph.StatusGlyph` 的 done 对勾，14×14）、以及签/块的淡底
#    （`SUCCESS_SOFT` + `SUCCESS_EDGE`，与失败签同构）。
# 2. **警告赭 `WARN`** —— **需要留意但没坏**：窗口是手填的 / 输出上限被裁 / 能力未声明 /
#    顶栏那一档更宽的权限。
# 3. **危险红 `DANGER`** —— **真的坏了**：探测失败 / 密钥没有 / 读写失败。
#    "不支持"不是故障（那是模型的既定事实），它说墨色——红只留给"该修的东西"。
# 4. **主色蓝 `WATER`** —— **可交互 / 正在进行**：链接、焦点环、发送键、运行中。
#    **主色不再兼任"成功"**：它一兼职，用户就分不出"这是能点的地方"和"这一格在报状态"。
#
# 这四支**只管颜色**，不参与字号与字重层级：层级仍然只由 12/13/14/15 四档字号与
# 400/600 两档字重表达（`AGENTS.md` 那两条纪律——「hover 是表面洗色，不是选中洗色」与
# 「600/700 不承担层级」——在本批里逐字未动，新色一律不碰这两处）。
#: 时间线竖线与圆点
TIMELINE = LINE_STRONG
#: 代码块（整块底色 + 1px 边）
CODE_BG = SINK
CODE_BORDER = LINE
#: 琥珀（"中风险"标签；用户主动拒绝的执行也用它，不当故障色）。
WARN_BG = "#F7EFE0"
WARN_TEXT = WARN
WARN_EDGE = "#E9D7B7"

INLINE_ACTIVE = WATER
#: 行内状态文字里的"好"那一档 = 成功那支绿（**不是**主色；主色只管可交互/进行中）。
INLINE_SUCCESS = SUCCESS
INLINE_FAILURE = DANGER
INLINE_WARNING = WARN
INLINE_INK = INK
INLINE_MUTED = INK_3
INLINE_META = INK_3
INLINE_RULE = LINE
INLINE_HOVER = WATER_SOFT
INLINE_RADIUS = 4

# ---------------------------------------------------------------- 字号（px）
H1_PX = 22
PAGE_TITLE_PX = 16
HEADER_TITLE_PX = 15
BRAND_PX = 14
BODY_PX = 14
AUX_PX = 12
#: 审批问句 / 模型提问（T-ASK）
ASK_PX = 15
#: 侧栏会话标题（比正文小一档，与 12px 相对时间分成两级）
RAIL_TITLE_PX = 13
#: 下限：任何中文正文不得小于这个值
MIN_TEXT_PX = 12

# ---------------------------------------------------------------- 圆角规范
#: 统一的圆角刻度：
#: - 卡片 / 输入区 / 失败块 / 消息气泡：12
#: - 对话框 / 窗口外框：14
#: - 输入框 / 代码块这类"字段级"表面：8
#: 任何新表面先归到这三个刻度之一，不要再出现 14/16/18 混用的散值。
#: （16 = 旧抽屉浮层的圆角；A1 换成整页接管之后没有任何表面再用它，令牌随之删除。）
RADIUS_CARD = 12
RADIUS_DIALOG = 14
RADIUS_FIELD = 8
#: 活动卡与输入卡（2026-11-21 视觉重做，用户口径 + Kimi Code 实截图）：运行事实卡
#: （待办 / 子任务 / 后台服务）与审批卡是一张**明确的大圆角表面**，composer 更圆润一档。
#: 卡内展开的次级软底表面 = 卡圆角 − 8，保证内外同心（落到已钉的 12 档上）。
RADIUS_ACTIVITY = 20
RADIUS_COMPOSER = 24
RADIUS_SECTION = RADIUS_ACTIVITY - 8
#: 活动卡的卡内距与槽间距（4px 栅格）。16/12 是"卡片大而舒服"的那一档：
#: 横向 16 让标题与正文都离边远一点，纵向 12 让三块挤在一起时仍有呼吸。
ACTIVITY_PAD_X = 16
ACTIVITY_PAD_Y = 12
ACTIVITY_GAP = 8
#: 卡内次级软底（明细 / 日志）的内距
ACTIVITY_SECTION_PAD = 12
#: 会话列表的两个自绘圆角（`chrome.RailItemDelegate` 的选中底与行内小按钮）。它们是
#: **Python 侧**画的，QSS 守卫管不到，所以同样收进这个刻度表里——不再有 9.0/6.0 这种
#: 只有委托自己知道的散值。
RADIUS_RAIL_ROW = RADIUS_FIELD
RADIUS_RAIL_ACTION = RADIUS_FIELD

# ---------------------------------------------------------------- 外框（窗口）
#: 窗口本体透明（`WA_TranslucentBackground`），真正的外框是里面那层
#: `QFrame#assistant-shell`：14px 圆角 + 1px 描边 + 外侧中性阴影。窗口因此是
#: "一张浮起来的圆角卡片"，而不是一块贴死窗口矩形的直角面板。阴影由
#: `panel._shell_shadow_pixmap()` 离屏渲染一次后缓存贴图（不挂在外壳上：挂外壳会让
#: 子控件每次重绘都重渲染整棵子树，实测 0.26 ms → 7.2 ms）。
RADIUS_WINDOW = RADIUS_DIALOG
#: 外框描边宽度（QSS 的 1px 由 `assistant-shell` 画）
WINDOW_FRAME = 1
#: 内圆角 = 外圆角 − 描边宽度：侧栏与主区的圆角与外壳同心，不会在角上露出
#: 一圈方背景（"圆角套圆角露白"）。
RADIUS_WINDOW_INNER = RADIUS_WINDOW - WINDOW_FRAME
#: 四边留给外壳阴影的透明边距（窗口透明，这一段只有阴影落下去）。
#: 12 恰好装得下下面这组参数的尾巴（第 12px 处 alpha 已降到 2-3，窗口边界上看不出裁切）。
SHELL_MARGIN = 12
#: 外壳阴影：中性深墨扩散，不用饱和蓝（第二版蓝光晕被否过）。
#: 实测贴边 1px 处 alpha≈31、到 12px 处降到 3（见 `_shell_shadow_pixmap`）。
SHELL_SHADOW_BLUR = 24.0
SHELL_SHADOW_DY = 3.0
SHELL_SHADOW_RGBA = (20, 40, 90, 70)

# ---------------------------------------------------------------- 几何
WINDOW_SIZE = (940, 680)
#: 窗口的**设计下限**：宽 860 保内容列（760 列 + 两侧 24px 轴 + 24px 外壳），
#: 高 580 保"细头 + 两轮消息 + 输入区"的 100% 档观感。
#: 它**不是**在每块屏上都成立：逻辑工作区 = 物理分辨率 ÷ 缩放 − 任务栏，
#: 1366×768 屏 @125% 只剩 582 高、@150% 只剩 512 高（比 580 差 68px，窗口比屏幕还高，
#: 输入区被推出屏幕下沿）。所以真正落到窗口上的最小尺寸由
#: :func:`fit_window_to_workspace` 按当前屏幕的可用逻辑尺寸夹一次，
#: 这块常量是"屏幕够大时的设计下限"（见 docs/PR-REPORT-HIDPI-SMALL-SCREEN-2026-10-31.md）。
WINDOW_MINIMUM = (860, 580)
HEADER_HEIGHT = 56
#: 辅助页（历史 / 设置 / 任务记录）自己的页头：标题 + 「返回对话」（+ 忙时那一行）。
#: 它排在细头下面，所以整页 = 细头 56 + 页头 56 + 正文。
PAGE_HEAD_HEIGHT = 56
#: 一轮消息顶部的**轻量操作行**（步骤摘要 + ⋯）；不是旧版 44px 工作单卡头。
CARD_HEAD_HEIGHT = 24
#: 签的高度与药丸半径 = 半高（Qt 不把 999 裁剪成圆）
TAG_HEIGHT = 22
TAG_RADIUS = TAG_HEIGHT // 2
#: 顶栏状态徽标专用（工作区 / 状态 / 免确认执行）：28px 药丸，半径 = 半高。
#: `TAG_*` 仍给其余 22px 表面（模式 chip、计划卡、任务记录菜单、卡菜单、harness 盾标）。
BADGE_HEIGHT = 28
BADGE_RADIUS = BADGE_HEIGHT // 2
#: 对话与设置共用同一档动作/字段行高；24 是 CHAT-PAGE-FORM 的定稿。
ACTION_ROW_HEIGHT = 24

# ---------------------------------------------------------------- 设置页几何（B1）
#: 设置页重构（2026-11-21）新增的五个几何令牌，四页共用（规格 §6.1）。数字全部落在
#: 4px 栅格上，`tests/test_assistant_settings_rows.py` 逐个验 `% 4 == 0`。
#:
#: **它们都不进 `TOKENS`**：本文件的 QSS 占位符表只装颜色与圆角，几何量
#: （`HEADER_HEIGHT` / `PAGE_HEAD_HEIGHT` / `ACTION_ROW_HEIGHT` …）一直是由 Python
#: 侧直接读的，这一组照既有先例办，不新开第二条真值。
#:
#: 页边距（上下左右各 24）
SETTINGS_PAGE_PAD = 24
#: 左列导航宽（现在是 220，B6 换成这个值后 940 窗口的内容列才真的拿到 720）
SETTINGS_NAV_WIDTH = 176
#: 组与组之间的空白（组间**不画线**，只靠这一段留白分组）
SETTINGS_GROUP_GAP = 24
#: 一行（标题 + 一句说明 + 右侧控件）的最小高。**不是从 Kimi 的 52 抄错的数**：
#: 本窗 940×680 比它小，13px 行高 18 + 4 + 12px 行高 17 ≈ 39，再加上下各 8 的内距
#: 就是 48 —— 这是"说明只占一行"时的实际最小可行值；说明换行时行自己长高，不裁字。
SETTINGS_ROW_MIN_H = 48
#: 行自身的上下内距
SETTINGS_ROW_PAD_Y = 8

#: 免确认徽标里的盾形图标边长
BADGE_ICON = 16
#: 输入区最低高度与多行自然增高上限
COMPOSER_HEIGHT = 56
COMPOSER_MAX_HEIGHT = 160
MAIN_MIN_WIDTH = 360
#: **内容列**（A1 单列外壳）：列宽 = ``min(CONTENT_COLUMN_MAX, 可用宽度 − 2 * CONTENT_AXIS_MIN)``。
#: 剩下的左右留白就是**内容轴**——细头标题、正文、输入区、辅助页标题共用同一条边缘，
#: 宽窗时列居中在轴里（不是整窗推公式）。窄端两侧仍有 CONTENT_AXIS_MIN 的呼吸。
CONTENT_COLUMN_MAX = 760
CONTENT_AXIS_MIN = 24
#: 消息格的角色宽度上限（A3 由**内容列**推导，不再是两个凭手感定的数）：
#: 用户引文可以吃满整列；助手正文右侧留着 28px 头像与 12px 间隙，所以少 40。
#: 具体上限还要再被"消息区可用宽度"夹一次（见 `cards.AssistantBubble.apply_available_width`）。
USER_MAX_WIDTH = 640
ASSISTANT_MAX_WIDTH = CONTENT_COLUMN_MAX - 28 - 12
#: 消息格里头像与正文之间的间隙（宽度账与布局间距用的是同一个数，不许两处各写一个）
MESSAGE_AVATAR_GAP = 12
#: **内容轴**的旧令牌：列还没顶到上限之前它就是两侧留白。保留它是因为它不是"历史遗留
#: 数字"——`CONTENT_COLUMN_MAX + 2 * CONTENT_AXIS == 824`，从 824 起列才封顶、轴才开始
#: 变宽。窄端由 `CONTENT_AXIS_MIN` 兜住，公式见 `panel.content_axis()`。
CONTENT_AXIS = 32
#: 代码块排版：12.5px 等宽、行高 150%、内边距 10/12
CODE_PX = 12.5
#: `QTextBlockFormat.setLineHeight(..., ProportionalHeight)` 的单位是**百分比**，
#: 不是倍数：150 = 150%，1.5 = 1.5%（A4 实测，见 `.scratch/assistant-45-completion/
#: a4-codeblock-probe.py` 与同目录报告）。旧值 1.5 因此等于"没有行高"，
#: 而容器高度却按 `lineSpacing() * 1.5` 记账——块底那片空白就是这么来的。
CODE_LINE_HEIGHT_PCT = 150
CODE_PAD_X = 12
CODE_PAD_Y = 10
#: 块头（语言标签 + 复制按钮）那一行的高度与它上方留白
CODE_HEADER_HEIGHT = 20
CODE_HEADER_PAD_Y = 4

#: 桌宠缩略图尺寸：侧栏品牌 36、消息里 28、空态 64
AVATAR_BRAND = 36
AVATAR_MESSAGE = 28
AVATAR_HERO = 64

# ---------------------------------------------------------------- 动效
#: 唯一的动效时长入口（QSS 没有 transition，全部靠 `QPropertyAnimation`）。
#: 只给表达状态变化的地方用；失败 / 停止 / 侧轨 hover / 抽屉开合一律 0ms。
MOTION_MS = 220

#: 一次性**入场**时长（2026-11-21 ops5.5 动效规范 P1；当前唯一消费者是用户刚发出的那条
#: 气泡的淡入）。规则：
#:
#: 1. 任何时长都写成 ``theme.motion_ms(theme.MOTION_ENTER_MS)``——不写字面量、不在别处
#:    再存一份；`motion_ms()` / `system_animations_enabled()` 是唯一判据入口。
#: 2. **退场与打断一律即时**：不新增 `MOTION_EXIT_MS` 之类的第二档（那会变成第二个死开关）。
#: 3. 必须低于 `MOTION_MS` 这条上限（守卫见 `tests/test_assistant_motion.py`）。
MOTION_ENTER_MS = 120

#: 系统"减少动画"的判据：这些 Qt UI 特效**全部**被平台关掉时，就当作"用户要求少动"。
#: 为什么是这一组：`QStyleHints` 没有"减少动画"这一项（Qt 6.11 实测只有
#: `useHoverEffects`），`QGuiApplication` 也没有 `reducedMotion()`；公开能力里对得上的
#: 读取点只有 `QApplication.isEffectEnabled(Qt::UIEffect)`——Windows 上它读的正是
#: 「辅助功能 › 视觉效果 › 动画效果」那一组系统设置（2026-10-31 实测：系统动画开着时
#: Windows 平台 `UI_AnimateCombo/Menu/Tooltip` 三项都是 True，offscreen 平台三项都是
#: False）。只问**动画**类特效（combo / menu / tooltip 的展开动画），不问 tooltip 的
#: 淡入淡出：那种与"屏幕上有没有东西在动"不是一回事，拿它当判据会把只是关了淡出效果的
#: 用户也变成零动效。
MOTION_EFFECTS = (
    Qt.UIEffect.UI_AnimateCombo,
    Qt.UIEffect.UI_AnimateMenu,
    Qt.UIEffect.UI_AnimateTooltip,
)


def system_animations_enabled() -> bool:
    """平台现在允不允许做动画（False = 系统"减少动画"开着）。

    判据是"**一个动画特效都不做**才算减少动画"：只关掉其中某一项（比如只要菜单动画）
    的用户仍然保留动效，否则一个无关的开关就会把整个面板变哑。

    取不到平台答案时**返回 True**（保留改前的行为）：探针失败不该悄悄改变观感，
    更不该让没有 QApplication 的纯函数调用方以为"系统关了动画"。
    """
    if QGuiApplication.instance() is None:
        return True
    # 函数级 import：`QApplication.isEffectEnabled` 是 QtWidgets 的静态入口，而本模块
    # 也被不建控件的调用方 import（令牌/样式只读），模块级 import 会把 QtWidgets 变成
    # 一条新的硬依赖。
    from PySide6.QtWidgets import QApplication

    try:
        return any(bool(QApplication.isEffectEnabled(effect))
                   for effect in MOTION_EFFECTS)
    except Exception:  # noqa: BLE001 - 平台探针失败只影响观感
        log.debug("系统动画开关读取失败（按允许动画处理）", exc_info=True)
        return True


def motion_ms(default: int = MOTION_MS) -> int:
    """统一取一个动效时长；系统"减少动画"开着时返回 0（直接落终态，不是变快）。"""
    if not system_animations_enabled():
        return 0
    return max(0, int(default))


# ---------------------------------------------------------------- 屏幕适配（A1）
def _as_pair(size) -> tuple[int, int]:
    """``QSize`` 或 ``(宽, 高)`` 都能读（屏幕给的是 QSize，测试与调用方常给元组）。"""
    if hasattr(size, "width"):
        return int(size.width()), int(size.height())
    return int(size[0]), int(size[1])


def fit_window_to_workspace(preferred, minimum, workspace):
    """把窗口的首开尺寸与最小高度夹进当前屏幕的**可用逻辑尺寸**。

    ``workspace`` 是 ``QScreen.availableGeometry()`` 的 (宽, 高)（已扣任务栏），
    ``None`` 表示查不到屏幕 —— 那时原样返回设计尺寸，绝不凭空缩窗。

    为什么只夹**高度**和"放得下的宽度"：
    - 高度是小屏笔记本真正撑不住的那一维（1366×768 @150% 只剩 512 高，比设计下限
      580 少 68px，输入区被推出屏幕）；
    - 宽度只有在"这块屏连最小宽都放不下"时夹了才有意义（放得下最小宽时窗口本身
      可以拖窄，而夹首开宽会让内容列在一开窗就跟别的批次量出来的几何不一致）。
      比最小宽还窄的屏（<860 逻辑宽，例如 1280×720 @150%）本批**不覆盖**，如实登记。

    返回值是 ``(minimum, size)``：``minimum`` 的高度 = ``min(设计下限, 工作区高)``，
    ``size`` 的高度 = ``min(首开高, 工作区高)``；宽度见上。行的像素高度、字号、
    Tab 顺序一个都没动——被压下去的只有消息区/辅助页的**滚动区**（它本来就是滚动区）。
    """
    preferred = (int(preferred[0]), int(preferred[1]))
    minimum = (int(minimum[0]), int(minimum[1]))
    if workspace is None:
        return minimum, preferred
    work_w, work_h = _as_pair(workspace)
    if work_w <= 0 or work_h <= 0:
        return minimum, preferred
    width = preferred[0]
    if work_w >= minimum[0]:
        width = min(preferred[0], work_w)
    return ((minimum[0], min(minimum[1], work_h)),
            (width, min(preferred[1], work_h)))


# ---------------------------------------------------------------- 字体
_SANS_CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Noto Sans SC",
    "Segoe UI",
)
_families: set[str] | None = None


def available_families() -> set[str]:
    """本机可用的字族集合（进程内缓存一次）。"""
    global _families
    if _families is None:
        try:
            _families = set(QFontDatabase.families())
        except Exception:  # noqa: BLE001 - 字体探测失败只影响观感
            log.debug("字体族探测失败（走回退）", exc_info=True)
            _families = set()
    return _families


def sans_family() -> str:
    families = available_families()
    for name in _SANS_CANDIDATES:
        if name in families:
            return name
    return QFont().family() or "Microsoft YaHei UI"


def mono_family() -> str:
    """等宽族（代码块用；与聊天窗执行卡同一支）。"""
    families = available_families()
    for name in ("Consolas", "Cascadia Mono", "Courier New", "Menlo", "DejaVu Sans Mono"):
        if name in families:
            return name
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family() or "Consolas"


def mono_font() -> QFont:
    font = QFont(mono_family())
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    font.setPixelSize(CODE_PX)
    return font


def sans_font(size: int, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    """系统黑体（像素号，与 QSS 的 px 同一把尺）。"""
    font = QFont(sans_family())
    font.setPixelSize(int(size))
    font.setWeight(weight)
    return font


# ---------------------------------------------------------------- 对比度
def _parse(value: str) -> tuple[float, float, float]:
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(char * 2 for char in text)
    if len(text) != 6:
        raise ValueError(f"不是 #RRGGBB：{value!r}")
    return tuple(int(text[index:index + 2], 16) / 255.0 for index in (0, 2, 4))  # type: ignore[return-value]


def _luminance(value: str) -> float:
    def channel(raw: float) -> float:
        return raw / 12.92 if raw <= 0.03928 else ((raw + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(value_) for value_ in _parse(value))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(foreground: str, background: str) -> float:
    """WCAG 相对对比度（1..21）。次级文字 ≥4.5、正文 ≥7 是本面板的准入线。"""
    first, second = _luminance(foreground), _luminance(background)
    high, low = max(first, second), min(first, second)
    return (high + 0.05) / (low + 0.05)


# ---------------------------------------------------------------- 主色取用
def accent_for(config) -> str:
    """面板主色（固定为蓝白工作台的主蓝）。

    第二版把主题强调色从面板里摘掉了（同屏两种蓝），第三版进一步固定成这一支：
    面板的蓝不再跟随聊天主题，`config` 参数只为保持公开接缝不破。
    """
    return PRIMARY


# ---------------------------------------------------------------- 样式模板
TOKENS = {
    "PAPER": PAPER,
    "SINK": SINK,
    "FIELD": FIELD,
    "LINE_STRONG": LINE_STRONG,
    "INK_2": INK_2,
    "INK_3": INK_3,
    "INK_4": INK_4,
    "SURFACE_PAGE": SURFACE_PAGE,
    "SURFACE_HOVER": SURFACE_HOVER,
    "SURFACE_SELECTED": SURFACE_SELECTED,
    "SURFACE_RULE": SURFACE_RULE,
    "WATER": WATER,
    "WATER_SOFT": WATER_SOFT,
    "DANGER": DANGER,
    "DANGER_SOFT": DANGER_SOFT,
    "GILT": GILT,
    "CANVAS": CANVAS,
    "SIDEBAR": SIDEBAR,
    "SIDEBAR_SOFT": SIDEBAR_SOFT,
    "SURFACE": SURFACE,
    "PRIMARY": PRIMARY,
    "PRIMARY_DEEP": PRIMARY_DEEP,
    "PRIMARY_SOFT": PRIMARY_SOFT,
    "INK": INK,
    "INK_MUTED": INK_MUTED,
    "LINE": LINE,
    "CARD_BORDER": CARD_BORDER,
    "FAIL": FAIL,
    "FAIL_BG": FAIL_BG,
    "FAIL_TEXT": FAIL_TEXT,
    "FAIL_EDGE": FAIL_EDGE,
    "SUCCESS": SUCCESS,
    "SUCCESS_SOFT": SUCCESS_SOFT,
    "SUCCESS_EDGE": SUCCESS_EDGE,
    "SUCCESS_BG": SUCCESS_BG,
    "INLINE_ACTIVE": INLINE_ACTIVE,
    "INLINE_SUCCESS": INLINE_SUCCESS,
    "INLINE_FAILURE": INLINE_FAILURE,
    "INLINE_WARNING": INLINE_WARNING,
    "INLINE_INK": INLINE_INK,
    "INLINE_MUTED": INLINE_MUTED,
    "INLINE_META": INLINE_META,
    "INLINE_RULE": INLINE_RULE,
    "INLINE_HOVER": INLINE_HOVER,
    "INLINE_RADIUS": str(INLINE_RADIUS),
    "TIMELINE": TIMELINE,
    "BORDER": BORDER,
    "BORDER_SOFT": BORDER_SOFT,
    "BORDER_STRONG": BORDER_STRONG,
    "RADIUS_CARD": str(RADIUS_CARD),
    "RADIUS_DIALOG": str(RADIUS_DIALOG),
    "RADIUS_FIELD": str(RADIUS_FIELD),
    #: 2026-11-21 视觉重做：运行事实卡 / 输入卡 / 卡内软底三档（QSS 里带 `px` 用）。
    "RADIUS_ACTIVITY": str(RADIUS_ACTIVITY),
    "RADIUS_COMPOSER": str(RADIUS_COMPOSER),
    "RADIUS_SECTION": str(RADIUS_SECTION),
    "RADIUS_WINDOW": str(RADIUS_WINDOW),
    "RADIUS_WINDOW_INNER": str(RADIUS_WINDOW_INNER),
    "TAG_RADIUS": str(TAG_RADIUS),
    "BADGE_RADIUS": str(BADGE_RADIUS),
    "CODE_BG": CODE_BG,
    "CODE_BORDER": CODE_BORDER,
    "WARN": WARN,
    "WARN_BG": WARN_BG,
    "WARN_TEXT": WARN_TEXT,
    "WARN_EDGE": WARN_EDGE,
    #: 弱强调从主色派生，避免旧亮蓝通过 alpha 色偷偷回到界面。
    "HOVER": "rgba(61, 81, 146, 0.08)",
    "PRESSED": "rgba(61, 81, 146, 0.14)",
    "HALO": "rgba(61, 81, 146, 0.16)",
}

QSS_NAME = "assistant_styles.qss"

#: 用户覆盖层的文件名（放在用户数据目录下，与 `config.json` 同级）。
#: 存在的意义：改配色、改令牌不用重打包——这是 2026-11-25 那条「user/ 覆盖层 + 热重载」
#: 的落点。**只覆盖颜色**，不覆盖几何与字号：几何在 Python 常量里被布局与几何断言同时
#: 引用，从一个 JSON 改它会得到"看起来能改、改完就崩"的东西。
USER_THEME_NAME = "theme.json"

#: 允许的色值写法。**这份白名单是安全边界**：令牌最终被拼进 QSS 文本，一个值是
#: `red; } QWidget { background: black` 就能注入任意规则。所以只认十六进制与 rgb()/rgba()，
#: 其余一律拒收并在日志里点名（不静默）。
#: 只认 **6 位** hex 与两种 rgb 写法。三条都踩过坑：
#: * **不收 8 位**：Qt 的 `#AARRGGBB` 是"透明度在前"，而写 JSON 的人照网页习惯写
#:   `#RRGGBBAA`（`#3D5192FF` 在 Qt 里会变成完全另一个颜色，且不报错）；
#: * **`rgb()` 只能三参、`rgba()` 必须四参**：三参 `rgba(1,2,3)` 是合法的 CSS 但不是
#:   合法的 Qt 值，接受了等于接受一条永远不生效的设置；
#: * 三位缩写也不收：它是"省了两个字符"的便利，代价是省错一位就变色且看不出来——
#:   这个文件是让人手写的，写全六位更省事。
_COLOUR_VALUE = re.compile(
    r"^#[0-9a-fA-F]{6}$"
    r"|^rgb\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*\)$"
    r"|^rgba\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*(?:0|1|0?\.\d{1,3})\s*\)$")


@lru_cache(maxsize=1)
def writable_tokens() -> frozenset:
    """真的能改到东西的那些令牌名：**从两份 QSS 里实际出现的 ``__NAME__`` 反推**。

    为什么不直接给 `TOKENS` 的键：那里有一批名字（`PAPER`、`WATER`、`DANGER`…）在两份
    样式表里一个占位符都没有（它们是给 Python 自绘零件读的常量），另外三个 `ACCENT*`
    只在渲染时临时塞进 values 表。把这些名字留给用户写，等于给了一堆"改了没反应、
    也不报错"的旋钮——比不给更糟。

    反过来也不做：**QSS 里出现但 TOKENS 里没有的名字不进白名单**（`apply_tokens` 只能
    换掉它认识的键，那种名字改了同样无效）。
    """
    here = Path(__file__).resolve().parent
    seen: set[str] = set()
    for name in (QSS_NAME, "settings_visual.qss"):
        try:
            text = (here / name).read_text(encoding="utf-8")
        except OSError:
            continue
        seen.update(re.findall(r"__([A-Z][A-Z0-9_]*)__", text))
    return frozenset(seen & set(TOKENS))


def reset_cached_stylesheets() -> None:
    """热重载时清掉样式表缓存（缓存键里塞不进"文件改了"）。

    要清的是 `_template`（模板那份），**不是** `stylesheet`——后者自 2026-11-26 起是普通
    函数（模板才缓存），对它调 `cache_clear` 会抛 AttributeError，而它是被 `attach_hot_reload`
    的防抖回调调用的：抛出去就等于热重载静默失效。
    """
    _template.cache_clear()
    try:
        from . import settings_visual

        settings_visual.stylesheet.cache_clear()
    except Exception:  # noqa: BLE001 - 设置页模块没装（无头/工具面）就不清，不影响对话页
        pass


def user_theme_path(config=None) -> Path:
    """用户覆盖层的位置：``<用户数据目录>/theme.json``。

    为什么跟着配置走而不是跟着程序走：打包升级会整个替换程序目录，用户手写的东西
    不许被升级抹掉（`characters/` 与技能目录是同一条纪律）。
    """
    from .. import config as config_mod

    base = None
    # 真 `Config` 暴露的是 `.path`（`pet/config.py`）；`config_path()` 只是历史上别处的
    # 叫法，两者都认——认错一个就等于"跟着配置走"从没生效过（写个测试替身也照样绿）。
    getter = getattr(config, "config_path", None)
    if callable(getter):
        try:
            base = Path(getter()).parent
        except Exception:  # noqa: BLE001 - 说不出来就走默认目录，不拦面板
            base = None
    if base is None:
        direct = getattr(config, "path", None)
        if direct:
            try:
                base = Path(direct).parent
            except (TypeError, ValueError):
                base = None
    if base is None:
        base = config_mod._default_base() / config_mod._app_dir_name()
    return base / USER_THEME_NAME


def load_user_theme(config=None) -> dict[str, str]:
    """读覆盖层；读不到/写坏了就返回空表（**不静默**：日志点名哪一条被拒）。

    键必须是 `TOKENS` 里已有的名字（外加 `ACCENT`/`ACCENT_SOFT`/`ACCENT_DEEP`）：写错一个
    字母就是一条永远不生效的设置，那比报错更难查。值必须是 `_COLOUR_VALUE` 认的写法。
    """
    path = user_theme_path(config)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        log.warning("用户主题读不了（按默认配色继续）：%s · %s", path, error)
        return {}
    if not isinstance(raw, dict):
        log.warning("用户主题必须是对象（按默认配色继续）：%s", path)
        return {}
    known = writable_tokens()
    accepted: dict[str, str] = {}
    for name, value in raw.items():
        key = str(name).strip().upper()
        if key not in known:
            log.warning("用户主题里没有这个令牌，已忽略：%s（%s）", name, path)
            continue
        text = str(value).strip()
        if not _COLOUR_VALUE.match(text):
            log.warning("用户主题的 %s 不是合法色值，已忽略：%r（%s）", name, text, path)
            continue
        accepted[key] = text
    return accepted


def stylesheet_values(config=None) -> dict[str, str]:
    values = dict(TOKENS)
    values.update(ACCENT=PRIMARY, ACCENT_SOFT=PRIMARY_SOFT, ACCENT_DEEP=PRIMARY_DEEP)
    # 覆盖层最后叠：顺序即优先级，用户写的赢过出厂值。
    values.update(load_user_theme(config))
    return values


def watch_user_theme(config, apply, *, owner=None) -> object:
    """盯着覆盖层文件，一变就重新套一遍样式表（热重载）。

    为什么盯**目录**也盯文件：多数编辑器是"写临时文件 → rename 覆盖"，那一瞬间路径上的
    inode 换了，只盯文件的 watch 会静默失效——第一次改能生效、第二次就不灵，那是最难查
    的一类"时好时坏"。目录信号到了就把文件重新 addPath 一次，watch 因此自愈。

    为什么防抖：rename 与写完之间有几十毫秒的窗口，读到半个 JSON 就退回默认配色，屏幕会
    闪一下。150 ms 是"人改完文件都过了这个时间"，不是体验参数。

    返回的对象**调用方必须持有**（`QFileSystemWatcher` 没人引用就被回收，热重载随之失效）。

    ``owner``（可选，一个 `QObject`）是这个 watcher 的 **Qt 父对象**，寿命因此被绑在宿主上。
    这不是省资源的细节，而是**必须**：`timer.timeout` 连的是一个闭包，不是 QObject 的绑定
    方法，Qt 对这种接收者持的是**强引用**——没有父对象时这份引用让整条 Python 引用环
    （watcher → 回调 → 宿主面板）永远可达，面板关掉之后既不会被回收，那枚 150 ms 定时器
    还会对着已销毁的 C++ 对象调一次 `_style`（`libshiboken: Internal C++ object already
    deleted`；真踩过：`tests/test_assistant_close_reopen.py` 那两条生命周期用例）。
    有父对象时 watcher 与定时器随宿主一起销毁，连接释放，引用环才回到可回收。
    """
    from PySide6.QtCore import QFileSystemWatcher, QObject, QTimer

    path = user_theme_path(config)
    watcher = QFileSystemWatcher()
    if isinstance(owner, QObject):            # 非 QObject 的替身一律不挂父（测试宿主）
        watcher.setParent(owner)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:                 # 目录建不出来：热重载失效，但面板照常开
        log.warning("用户主题目录建不出来（改动需要重启才生效）：%s · %s", path.parent, error)
        return watcher
    watcher.addPath(str(path.parent))
    if path.exists():
        watcher.addPath(str(path))

    timer = QTimer(watcher)
    timer.setSingleShot(True)
    timer.setInterval(150)
    timer.timeout.connect(apply)

    def _changed(_watched: str) -> None:
        # 目录信号说明"这个目录里的东西动过"：把**目录**与**文件**都重新挂一遍。
        # 只补文件是不够的——目录被删（或整个用户目录被清理）时 `directories()` 会变空，
        # 之后重建文件再也没有信号能把 watch 叫醒，热重载从那刻起静默失效到重启为止。
        if str(path.parent) not in watcher.directories() and path.parent.is_dir():
            watcher.addPath(str(path.parent))
            log.info("用户主题目录重新挂上 watch：%s", path.parent)
        if str(path) not in watcher.files() and path.exists():
            watcher.addPath(str(path))
        timer.start()

    watcher.fileChanged.connect(_changed)
    watcher.directoryChanged.connect(_changed)
    # 让两个子对象跟着 watcher 活：watcher 被回收时 timer 与回调一起走，不留悬挂信号。
    watcher._theme_timer = timer  # noqa: SLF001 - Qt 没给挂子对象的位置，这一格就是它
    watcher._theme_apply = apply  # noqa: SLF001 - 同上，防回调被提前回收
    return watcher


def attach_hot_reload(panel) -> None:
    """给面板装上覆盖层热重载（**幂等**：已经装过就什么都不做）。

    面板骨架只留一行调用——行数预算是骨架的约束，接线细节归本模块（与
    `state_row.attach_state_action` 同一条做法）。watcher **既是面板的 Python 属性、
    也是它的 Qt 子对象**（`owner=panel`）：前者让它不被回收，后者让它在面板销毁时一起
    走——只做前一半会把面板钉住（见 `watch_user_theme` 的 `owner` 说明）。
    """
    if getattr(panel, "_theme_watcher", None) is not None:
        return
    raw = getattr(panel, "_style", None)
    if not callable(raw):
        return

    def apply() -> None:                     # 先清缓存再重套：否则拿回的还是旧令牌
        reset_cached_stylesheets()
        raw()
    panel._theme_watcher = watch_user_theme(
        getattr(panel, "config", None), apply, owner=panel)


def apply_tokens(template: str, values: dict[str, str]) -> str:
    """把 ``__NAME__`` 换成色值（长名先换，避免 ``PRIMARY`` 吃掉 ``PRIMARY_SOFT``）。"""
    text = str(template)
    for key in sorted(values, key=len, reverse=True):
        text = text.replace(f"__{key}__", str(values[key]))
    return text


@lru_cache(maxsize=4)
def _template() -> str:
    path = Path(__file__).resolve().parent / QSS_NAME
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        log.warning("助手样式文件读取失败（用空样式）：%s", path)
        return ""


def stylesheet(config) -> str:
    """读同目录的 QSS 模板并替换令牌（读不到就退化成空样式，不拦面板）。

    模板本身缓存（它随包走、不会变），**令牌每次都重算**——用户覆盖层改了要立刻生效。
    """
    return apply_tokens(_template(), stylesheet_values(config))
