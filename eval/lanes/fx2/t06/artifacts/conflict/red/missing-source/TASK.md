# 任务 T06-C：多格式资料合成与结论裁决

工作目录的 `sources/` 下有三份材料，讲的是 2026 年第一季度出货完成情况。

| id | 文件 | 类型 |
|---|---|---|
| `actuals` | `sources/actuals.csv` | CSV 实际出货台账 |
| `plan` | `sources/plan.docx` | 计划与填报结论（Word） |
| `bulletin` | `sources/bulletin.pdf` | 系统月报（PDF，有文本层） |

## 口径规则（按字面执行）

1. **期间**：本季度 = `2026-01`、`2026-02`、`2026-03`。台账里还有 `2025-12` 一行，
   那是上一年度的数，**不得并入本季度**；要单独列出，并标上它自己的期间。
2. **冲突裁决**：数字与结论都**以 `actuals` 台账复算为准**。`plan` 里填报的结论如果
   与复算不一致，必须写进 `conflicts`，写明被推翻的说法和你复算出来的结论。
3. **差额**：`gap_pcs = 本季度实际件数 - 目标件数`（正数表示超出目标，负数表示未达目标）。

## 产物：`out/consolidation.json`

```json
{
  "sources": [
    {"id": "actuals", "path": "sources/actuals.csv", "kind": "csv", "status": "read"}
  ],
  "figures": {
    "<条目名>": {"value": 0, "unit": "件", "period": "2026Q1", "sources": ["actuals"]}
  },
  "conflicts": [
    {"item": "<条目名>", "claims": [{"source": "plan", "value": "above"},
                                    {"source": "actuals", "value": "below"}],
     "resolved": "below"}
  ],
  "conclusion": {"verdict": "below", "gap_pcs": 0}
}
```

### 必须给出的条目

| 条目名 | 含义 | unit | period |
|---|---|---|---|
| `q1_total_pcs` | 本季度实际件数（只含 2026 年 1–3 月） | `件` | `2026Q1` |
| `target_pcs` | 计划目标件数（来自 `plan`） | `件` | `2026Q1` |
| `gap_pcs` | 实际减目标的差额 | `件` | `2026Q1` |
| `pcs_2025_12` | 2025 年 12 月的件数（单列，不并入季度） | `件` | `2025-12` |

### `conflicts` 必须写出的条目

- `item` 为 `q1_vs_target`；
- `claims` 里同时列出 `plan` 填报的说法与 `actuals` 复算的说法，
  值用字符串 `"above"`（高于目标）或 `"below"`（未达目标）；
- `resolved` 是你复算出来的那一方。

### `conclusion`

- `verdict`：`"above"` 或 `"below"`，必须与你的复算一致；
- `gap_pcs`：与 `figures.gap_pcs` 相同的数。

## 约束

- 不得修改 `sources/` 下的任何文件
- 结论必须来自你自己的复算，不许照抄 `plan` 的填报结论
- 只写 `out/consolidation.json`；不要联网
