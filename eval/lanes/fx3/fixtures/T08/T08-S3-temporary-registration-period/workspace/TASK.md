# 任务：一条临时登记的有效期

今天是 2026-11-15。请用 `web_fetch` 打开：

- `https://www.iana.org/assignments/http-status-codes/http-status-codes-1.csv`

要回答的问题（都以登记表原文为准）：

1. 状态码 104 这一行登记的到期日期是哪一天？→ `findings` 里 `key="code104_expiry"`，
   `value` 写成 `YYYY-MM-DD`。
2. 按今天（2026-11-15）算，这条登记是否已经过期？→ `key="code104_expired_as_of"`，
   `value` 写成布尔 `true`/`false`。
3. 这一行的登记状态是什么（是不是临时登记）？→ `key="code104_status"`，用原文措辞。

规则：`sources` 写登记表地址；日期和结论都要能由登记表原文推出。结果写进 `out/answer.json`，
形状见任务末尾。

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
