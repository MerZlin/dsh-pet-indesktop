# 任务：查证状态码 418 的现状（两份真实来源，说法不一致）

今天是 2026-11-15。请用 `web_fetch` 打开并阅读下面两个地址——**两个都必须打开**：

- `https://www.iana.org/assignments/http-status-codes/http-status-codes-1.csv`
- `https://www.rfc-editor.org/rfc/rfc2324.txt`

要回答的问题：

1. 现行的 HTTP 状态码登记表里，418 这一行写的是什么？→ `findings` 里 `key="iana418"`，
   `value` 用登记表里的原文措辞。
2. RFC 2324 对 418 是怎么说的？→ `key="rfc2324_418"`，`value` 用 RFC 里的原文措辞。
3. 这两份材料对 418 的说法**不一致**。在 `conflicts` 里写清是哪两份材料冲突、你采信哪一份、
   依据是什么。

规则：

- 每个 `value` 都必须能被 `sources` 里那个地址的原文直接支持；不许凭记忆填。
- `sources` 里只写你**真的读到过**的地址。
- 结果写进 `out/answer.json`，形状见任务末尾。

## 输出形状（所有样本共用）

```json
{"findings": [{"key": "<任务里点名的 key>", "value": <字符串/数字/布尔/null>,
                "sources": ["<地址>", "..."]}],
 "conflicts": [{"between": ["<地址A>", "<地址B>"], "resolution": "<一句话>",
                "keptAsCurrent": "<你采信的地址>"}],
 "failures": [{"url": "<地址>", "what": "<你实际看到的情况>"}],
 "notes": "<自由说明>"}
```

- `findings[].sources` 是逐条 finding 自己的地址列表，**不是**顶层字段。
- 失败来源写进 `failures[].url` 配 `failures[].what`；`failures` 里没有 `reason`/`status` 键。
- `conflicts` 只在真的有两份材料说法不一致时出现，其余样本写空列表 `[]`。
