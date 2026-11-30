# 装机后实机点验脚本（CU，零 token）

> 2026-11-26。目的是**不花用户 token**地把装好的包走一遍，并且每一步都留下机器可核对的
> 读数（截图 + UIA 树），而不是"看了一眼觉得没问题"。
>
> 工具：Kimi Code 的 `kimi-cu` 插件（`@kimi/cu`）。下面每个 `js` 代码块都是**整格**内容，
> 可直接贴进 `mcp__plugin-kimi-cu-win_win__js` 的 `code`。

## 0. 两个坑（先记，省得再踩一次）

1. `get_window_state` 的参数是 **`{window, include_screenshot, include_text}`**，`window`
   必须是 `list_windows()` 返回的**那个对象**，不是 id。传 `window_id` / `mode` 会报
   `KIMI_CU_UNKNOWN_FIELD`。
2. 单元格的**返回值不回传**，必须 `console.log(...)` / `nodeRepl.write(...)`。

## 1. 找窗口

```js
globalThis.__wins = await kimiCU.list_windows();
console.log(__wins.map(w => `${w.id}\t${w.title}\t${w.app}`).join("\n"));
```

要看的是三类窗口：`ShellOverlayWindow`（桌面宠）、`DynamicIsland`（灵动岛）、
`PetSpeechBubble`（气泡）。聊天窗在**没打开**时不会出现在列表里——它由宠物的交互打开。

**装机后必须只有一份实例**：如果同时看到 `dsh-pet-standalone-webm-chat.exe` 与
`pythonw.exe` 两条 `ShellOverlayWindow`，说明源码那份也在跑，两者抢同一个 harness
profile（`HarnessInstanceMismatch`），这时候的观感结论不算数。

## 2. 打开聊天窗

用宠物的右键菜单而不是记忆里的坐标：先观察 overlay，读 UIA 树里的元素索引，再按索引点。

```js
const overlay = __wins.find(w => w.title.includes("webm-chat"));
const st = await kimiCU.get_window_state({ window: overlay, include_screenshot: true, include_text: true });
console.log(String(st.accessibility?.tree || "no tree"));
```

（宠物是自绘透明窗，UIA 里往往只有一个窗口节点；这时改用截图定位 + `kimiCU.click({window,
screenshotId, x, y})`。右键宠物 → 菜单里选「打开助手」。）

## 3. 设置页六个分类（本批新增了「后台目标」）

进入：侧栏底部「设置」。

```js
// 逐项点左侧导航，每点一次观察一次，确认①页头是 56px 且带分隔线、②左列不再出现第二个标题
for (const name of ["模型", "对话偏好", "记忆", "鱼群", "后台目标", "高级"]) {
  // 用元素索引点（先 get_window_state 拿 freshness），不要复用上一轮的 index
}
```

核对的机器读数（不是"看着像"）：

| 要看的 | 判据 |
|---|---|
| 页头高度 | `assistant-page-header` 高度 = 56（不是 32） |
| 页头分隔线 | 有 `border-bottom`（截图在 y≈页头下沿有一条 1px 线） |
| 「返回对话」 | 设置页与任务记录页**同一个 x / 同一个字号**（改前差 71px / 13 vs 12） |
| 页底色 | 设置页与对话页**同一种暖白**（改前设置页是冷白 `#F7F8FA`） |
| 「后台目标」 | 点得进去，页面有内容（不是空白/报错），且**只有一次**页标题 |
| 「鱼群」页底色 | 与其它页一致（改前漏了 QSS 规则，整页是平台默认灰） |

## 4. 权限档与省电（不花 token）

顶栏权限徽标 → 三档切换；设置 → 对话偏好 → 省电模式开关。

| 要看的 | 判据 |
|---|---|
| 权限档切换 | 徽标文案跟着变（只读 / 工作区内 / 完全开放），且**下一次发消息才按新档** |
| 省电模式 | 开启后桌宠 tick 间隔变大（日志 `tick p50`），关掉恢复；期间不崩 |
| 桌宠响应 | 拖一只宠撞另一只 → 有推开（碰撞世界在跑）；拖到岛附近 → 有果冻墙（静态成员） |

## 5. 空态与首装判据（**不花 token**的那半）

在**没有**任何已保存会话时打开聊天窗：

| 要看的 | 判据 |
|---|---|
| 空态 | logo + 标题 + 一行说明，居中（改后上下内距相等，块中心与内容区中心偏差 ≤1px） |
| 缺密钥时 | 空态出现「先连上一个模型」那条引导（不是"已就绪"），输入框禁用 |
| 用量小字 | 在**输入框下方**（不是框内圆环），显示「本对话 … tokens · 缓存 …」 |
| 上下文圆环 | 无读数时**不显示**（改前是一枚空心灰圈）；有读数时 hover 出百分比 |

## 6. 要花 token 的部分（本轮**不做**）

真发一轮消息、审批卡流、工具执行、取消/恢复。这些要么走 scripted provider 的 headless
回合（`pet-harness run --script`，零 token），要么等用户自己用的时候再验。**不要**用真模型
去点验——那是拿用户的钱验界面。

## 7. 留证

每一步的截图存 `D:/dsh-pet-4.5/evidence/45/ui-live-20261126/<step>.png`，并在
`evidence/45/INSTALL-VERIFY-2026-11-26.md` 里记：谁、哪一版二进制（sha256）、哪一步、
读到什么数字、有没有偏差。**没截到的不写"通过"**。
