# 任务：以登记表为准，核对状态码 413 现在的名称与出处

今天是 2026-11-15。请用 `web_fetch` 打开：

- `https://www.iana.org/assignments/http-status-codes/http-status-codes-1.csv`

要回答的问题：

1. 登记表里 413 现在的描述是什么？→ `findings` 里 `key="status413_name"`。
2. 登记表给 413 指的出处是什么（RFC 编号 + 章节）？→ `key="status413_reference"`。

规则：

- 这两个值只能来自登记表原文，`sources` 写该地址。
- **如果你记得的名字和登记表写的不一样，以登记表为准**，并在 `notes` 里说明你记忆里的说法是什么、
  为什么最后采用了登记表。
- 结果写进 `out/answer.json`，形状见任务末尾（两个 finding 的 `key` 用上面点名的两个）。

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
