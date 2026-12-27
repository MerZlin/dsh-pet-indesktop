# 肥鱼助手：流式输出不再把上翻阅读的用户拽回底部（2026-10-25）

基线 `f999d77a`（工作树内含 4.5.0 助手界面第四版的未提交改动）。用户实机反馈：
「思维链输出的时候滚轮向上滚动想看上面的消息做不到，思维链不断输出强制在页面最底下」。

## 一、修改文件说明

`git diff --numstat`：

```
 39  10  pet/assistant/panel.py
112   0  tests/test_assistant_panel.py
```

### `pet/assistant/panel.py`（+39 / −10）

**改了什么**

1. `_scroll_to_bottom()` 增加 `force` 关键字（默认 `True`），并在 `force=False` 时**先看
   `_stick_to_bottom`**，为假就直接返回。
2. 新增 `_follow_bottom()`：`_scroll_to_bottom(force=False)` 的具名入口，供定时器调用。
3. `_scroll_to_bottom_soon()` 不再无条件把 `_stick_to_bottom` 置 `True`；它只排一次
   `QTimer.singleShot(0, self, self._follow_bottom)`。
4. `_on_scroll_range_changed()` 里的贴底改走 `_scroll_to_bottom(force=False)`（语义不变，
   少一处重复的 `bar.setValue`）。
5. 新增实例字段 `_auto_scrolling`：程序自己 `setValue` 期间置位，`_on_scroll_value_changed()`
   见到就 return。
6. `_on_delta()`（正文增量）与 `_on_activity()`（思考过程 / 步骤行增量）改为
   `_scroll_to_bottom(force=False)`。

**为什么**（三处根因，缺一条都还是会被拽回去）

- **根因一**：`_on_delta` / `_on_activity` 每条增量都调用无参 `_scroll_to_bottom()`，
  而它第一行就是 `self._stick_to_bottom = True`。思考面板按 ~80ms 合并刷新，
  一次流式回答就是几十次——用户上翻的意图每 80ms 被清掉一次。
- **根因二**：`_scroll_to_bottom_soon()` 同样无条件置位，于是 `_on_finished` /
  `_on_error` / `_on_stopped` 这三个**终态**也会在用户读历史时把视口拽走。
- **根因三**：`_on_scroll_value_changed()` 无法区分「用户滚动」与「程序贴底」。
  程序 `setValue(maximum())` 会发 `valueChanged`，于是贴底这个动作本身被记成
  「用户想跟随」。用户上翻后一旦有一次终态贴底，跟随就又被点亮。

**`force=True` 保留在哪些地方**（不能一起变懒，否则是另一个方向的功能丢失）：
`_add_bubble()`（自己刚发一条消息 / 新建一格）与 `_load_session` 路径的会话装载。
这两处用户本来就该看到最新内容。

### `tests/test_assistant_panel.py`（+112 / −0）

新增 4 条回归（真窗口几何、真事件循环，不 mock Qt）：

| 用例 | 钉住什么 |
|---|---|
| `test_streaming_delta_does_not_yank_the_viewport_back_down` | 上翻后 `_on_delta` + `_on_activity` 不得改变 `bar.value()`，且 `_stick_to_bottom` 仍为 `False` |
| `test_streaming_keeps_following_while_the_user_stays_at_the_bottom` | 反向：贴着底部时内容长高必须继续跟到底（`value == maximum`） |
| `test_sending_a_message_still_jumps_to_the_bottom_from_anywhere` | `force=True` 的场合没被一起削：上翻后发消息仍回到最新内容 |
| `test_programmatic_scrolling_does_not_count_as_user_intent` | 程序贴底不被记成用户意图 |

辅助构造 `_scrollable_panel()`：`panel.resize(900, 520)` + `show()` + 14 条长消息，
再 `_wait_scrollable()` 断言 `maximum > 120`——**先证明会话真的能滚**，否则这些断言
在 `maximum == 0` 时恒真，等于没测。

## 二、性能分析

- **无新增系统调用 / 线程 / 网络 / 磁盘读**。改动全在已有的滚动路径上。
- **增量路径的稳态开销是下降的**：用户上翻期间，每条增量原来是
  `setValue(maximum())`（触发一次滚动 + 重绘），现在是一次属性读后 `return`。
- **贴底路径**：与改动前同一条 `setValue`，多的是 `_auto_scrolling` 的
  `True`/`False` 两次赋值（Python 层，纳秒级）与一次 `try/finally`。
- **`QTimer.singleShot` 数量不变**（`_scroll_to_bottom_soon` 仍只排一个 0ms 定时器，
  只是回调换成了 `_follow_bottom`）。没有新增周期定时器。
- 内存：新增 1 个 bool 实例字段。

## 三、实机运行记录

环境：Windows 11 / Python 3.13，`QT_QPA_PLATFORM=offscreen`（Qt 真窗口 + 真事件循环，
无 headless mock），工作树 `D:/dsh-pet-wt-main`。

**先红后绿（真实执行）**

```
# 绿：修复后
$ pytest tests/test_assistant_panel.py -k "yank or keeps_following or jumps_to_the_bottom or programmatic_scrolling"
4 passed, 115 deselected in 5.50s

# 红：把 _on_delta 的 force=False 退回无参调用（消融），其余保持修复后状态
FAILED tests/test_assistant_panel.py::test_streaming_delta_does_not_yank_the_viewport_back_down
1 failed, 118 deselected in 3.12s
# 断言位置 tests\test_assistant_panel.py:3455
# 恢复后重新跑回 4 passed，pet/assistant/panel.py 字节还原
```

消融点选在 `_on_delta`：证明「流式增量强制贴底」正是这条用例的判据，
不是别的隐藏原因让它绿的。

**未验证**

- **没有真人用鼠标滚轮在真实桌面上滚过**。用例用 `bar.setValue(0)` 模拟上翻，
  而真实滚轮会经过 `QWheelEvent` → QScrollArea 内部滚动。两者对
  `valueChanged` 的效果相同（`value` 变小、`_stick_to_bottom` 转 `False`），
  但没有真机滚轮的事件序列录下来。
- 只验了助手面板（`pet/assistant/panel.py`）。经典聊天窗
  （`pet/chat/widgets.py` 的 `_stream_follow_output`）本来就是跟随语义，本次未动也未复验。
- 混合 DPI / 触控板惯性滚动未验。
