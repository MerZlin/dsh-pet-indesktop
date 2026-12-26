# 打进包里的第三方 / 外部技能：来源与许可

> 2026-11-26。用户口径：「那些工具插件既然不好直接内置，那我们就直接塞进包里」——把
> 已装插件的**技能文档**随产品一起发，模型不必等用户在宿主里装插件才看得见这些做法。
>
> 这一份是**来源账**，不是许可证正文。许可证正文跟着各技能目录自己的 `LICENSE` / 上游
> 仓库走；本文件只回答「这一段是谁的、什么版本、什么许可、为什么允许它在这里」。

## 一、技能与来源

| 技能目录 | 来源插件 | 版本 | 许可 |
|---|---|---|---|
| `a11y-debugging` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `chrome-devtools` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `chrome-devtools-cli` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `cookie-debugging` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `debug-optimize-lcp` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `memory-leak-debugging` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `troubleshooting` | `chrome-devtools-mcp` | 1.10.5 | Apache-2.0 |
| `chrome-extensions` | `modern-web-guidance` | 0.0.197 | Apache-2.0 |
| `kimi-cu` | `kimi-cu-win` | 0.3.13 | **Proprietary** |
| `kimi-webbridge` | `kimi-webbridge` | 1.11.3 | **Proprietary** |

同批已入包（更早就在 `assets/skills` 里，不是本轮加的）：`kimi-word` / `kimi-pdf` /
`kimi-excel` / `modern-web-guidance` / `superpowers` 的 19 个技能。

## 二、许可边界（**发布前必须处理**）

- 7 个 `chrome-devtools-mcp` 技能与 `chrome-extensions` 是 **Apache-2.0**：可以随包发，
  但 Apache-2.0 要求保留版权与许可声明——发版时它们各自的 `LICENSE` 必须一起进包，
  且 `NOTICE` 里要能查到来源。
- `kimi-cu` 与 `kimi-webbridge` 标的是 **Proprietary**（Moonshot AI）。本机树里复印一份
  自用没问题；**一旦对外发安装包，就是把别人的专有内容重新分发**。发版前二选一：
  ①把这两个目录从 `assets/skills` 移出（用户在宿主里装了插件照样能用）；
  ②拿到书面许可。没定之前不要打发布包。

## 三、技能 ≠ 能力

这些技能描述的工具**不随包提供**，缺的是运行时：

| 技能 | 缺的运行时 | 现状 |
|---|---|---|
| `chrome-devtools` 那一族 | Node + `npx chrome-devtools-mcp@latest` | 未随包；本机有 Node 才可用 |
| `kimi-cu` | Node ≥24.15 + KimiCU native runtime（由官方 setup 脚本装到系统） | 本机靠手工注入 Node 24 才能起 |
| `kimi-webbridge` | 浏览器扩展 + bridge 进程 | 未随包 |

技能目录只提供**做法**，工具缺失由 `crates/pet-tools/src/skills.rs` 的依赖体检如实报
`present / missing / unverifiable`——所以「技能在、工具不在」是显式状态，不会被当成
能力已经具备。
