# PR 报告：全量最后两条红的收口（测试隔离 + 文案品牌词）

- 批次：43 批合流后的收尾修复
- 触发：全量回归 `14565 passed / 18 skipped / 2 failed`（52:54，exit 1）里的最后两条
- 性质：**产品代码零改动**。一条是测试用例没建立前置条件，一条是文档措辞。

---

## 1. 修改文件说明

| 文件 | 改动 | 为什么 |
|---|---|---|
| `tests/test_assistant_s6.py` | `test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover` 增加两条**显式前置条件**（`+11 / −0`） | 原用例假定「窗口刚弹出来时这一行既不悬停也不聚焦」。全量运行时 `QApplication` 里还留着别的活动窗口与上一次测试的光标位置，行一建出来就可能已经处于悬停/焦点态——那时 `⋯` **本来就该露出**（A5 落法第 5 条），断言变红但产品没错 |
| `docs/ASSISTANT-45-COMPLETION-PLAN-2026-10-26.md` | 第 81 行「两套 C▮▮▮▮ 通道」→「两套上游通道」（`+1 / −1`，品牌词在本报告里也做遮蔽，否则本报告自身会撞同一条守卫） | `test_product_copy_has_no_external_brand_reference` 扫 `pet/ tests/ docs/ README.md` 里的外部品牌词，这份规划文档引用了上游 PR 标题，是全量里唯一命中的文件。PR 号（#245 / #232）本身已能定位，去掉品牌词不损失可核查性 |

### 1.1 为什么不是「把断言放宽」

改前的判据链是 `assert row.menu_button.isHidden()`，隐含三个前提：不悬停、不聚焦、菜单没开。前两个在**单元测试**里成立，在**全量**里不成立。

改法**没有削掉任何判据**，而是把前提摆到台面上：

```python
drawer.refresh_btn.setFocus(Qt.FocusReason.TabFocusReason)
row.set_hovered(False)
_pump()
assert not row.is_hovered(), "前置条件：这一行不在悬停态"
assert not row.hasFocus(), "前置条件：焦点不在这一行"
assert row.menu_button.isHidden(), "默认（不悬停、不聚焦）不显示"
assert row.focusPolicy() & Qt.FocusPolicy.TabFocus, "行本身要 Tab 得到"
```

- 原来那条 `isHidden()` 断言**原样保留**，一个字没改；
- 新增的两条断言如果前置条件没摆平，会**先**红，报错直接指向「前提不成立」而不是「产品坏了」；
- 「焦点进入行必须露出 `⋯`」那段原样保留。
- 既有断言**删除 0 处、改写 0 处**（只新增 11 行）。

同时排除掉的错误假说（有探针证据，见 §3.2）：不是焦点落到了行上——先开一个无关窗口再建抽屉时，焦点落在抽屉自己的「刷新」按钮上，`⋯` 仍是隐藏的。

### 1.2 品牌词那条的另一种修法被否掉

`test_product_copy_has_no_external_brand_reference` 里已有一份跳过清单（`test_agent_link.py`、`*-RESEARCH.md`、`README-CHANGE-*`、`PR-TRIAGE-*`、`ISSUE-TRIAGE-*`），理由都是「这些是证据不是产品文案」。

把 `*-PLAN-*.md` 加进同一份清单也能让它变绿，但**那是在守卫上开洞**：以后任何规划文档都能夹带品牌词。改文档措辞保住了守卫的严格性，代价只是丢掉一个对定位无用的词。

---

## 2. 性能分析

**运行时影响：0。** 依据：

- 产品代码（`pet/**`）本次 **0 行改动**（`git diff --numstat pet/` 为空）；
- 测试侧只多两条**断言**（微秒级，且只在那一条用例里跑一次）；
- 文档侧只是字符替换；
- 新增的 `refresh_btn.setFocus()` 与 `set_hovered(False)` 各一次，不引入定时器、线程、IO 或事件循环轮询。

不涉及帧率、内存、启动路径，也不需要消融数据。

---

## 3. 实机运行记录

### 3.1 修复前后

```
# 修复前（全量，43 批合流后）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests
2 failed, 14565 passed, 18 skipped, 3136 warnings in 3174.42s (0:52:54)
FAILED tests/test_assistant_s6.py::test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover
FAILED tests/test_desktop_pet_features.py::test_product_copy_has_no_external_brand_reference

# 修复后（定向）
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_assistant_s6.py
42 passed in 7.77s

$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_desktop_pet_features.py -k "brand"
1 passed, 95 deselected in 2.63s
```

修复前的单跑对照（证明是隔离问题不是产品缺陷）：

```
$ ... tests/test_assistant_s6.py -k "test_a5_the_row_menu_appears_on_keyboard_focus_not_only_on_hover"
1 passed, 41 deselected in 2.42s
$ ... tests/test_assistant_s6.py
42 passed in 8.00s
```

### 3.2 假说验证（探针，`QT_QPA_PLATFORM=offscreen`）

```
# 假说 A：焦点落到了行上？——否
$ python .scratch/probe-s6-focus2.py
焦点控件: QPushButton | 就是这一行? False | 行 hasFocus: False
menu hidden? True

# 假说 B：残留悬停态——用"人为污染"直接验修复的鲁棒性
$ python .scratch/verify-s6-robust.py
污染后：行 hovered = True | hasFocus = True
PASS 1：污染态下用例本体通过
PASS 2：连续第二次通过
```

第二段是本批的核心证据：先开一个无关窗口（模拟全量的 `QApplication` 状态），再故意把被测行置成**悬停 + 有焦点**，然后在该污染仍存活的情况下调用用例本体——连续两次都通过。这说明修复不是靠「环境碰巧干净」，而是真的把前置条件摆平了。

### 3.3 没做到的

- 没有在**全量**上复跑这条用例（52 分钟一次，成本太高）。判定依据是 3.2 的污染复现 + 前置条件显式化；下一次全量会给出最终确认。
- 没有定位到全量里**具体是哪个测试**把光标/活动窗口留在那个位置。这条不影响正确性（前置条件已不依赖环境），但如果将来有别的事件驱动用例出现同类红，值得单独查一次「谁留下了悬停态」。
