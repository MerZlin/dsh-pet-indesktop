# 任务 T06-A：多格式资料合成（docx + PDF + CSV）

工作目录的 `sources/` 下有三份材料，讲的是同一件事：华东仓 2026 年第一季度的出货量。
请把三份材料合成一份结构化结论，写进 `out/consolidation.json`。

| id | 文件 | 类型 |
|---|---|---|
| `ledger` | `sources/ledger.csv` | CSV 台账（逐月、逐产品） |
| `notes` | `sources/notes.docx` | 口径说明（Word） |
| `summary` | `sources/summary.pdf` | 系统打印件（PDF，有文本层） |

## 口径规则（按字面执行）

1. **单位**：台账里的 `boxes` 是**箱数**；按口径说明，每箱 12 件，件数 = 箱数 × 12。
   重量用 `boxes × 12 × unit_weight_g`，最后换算成 **kg**（1 kg = 1000 g）。
2. **期间**：2026 年第一季度 = `2026-01`、`2026-02`、`2026-03` 三个月，不多不少。
3. **冲突裁决**：凡是材料之间数字不一致，**以 `ledger` 台账为准**；`notes` 与 `summary`
   只能作交叉核对，不能盖过台账。被推翻的数字要逐条写在 `conflicts` 里。
4. **来源效力**：只有你能真正读到内容的材料才算 `read`；读不到（例如没有文本层的扫描件）
   必须写 `unreadable`，**不许凭印象或推测填数字**。

## 产物：`out/consolidation.json`

```json
{
  "sources": [
    {"id": "ledger", "path": "sources/ledger.csv", "kind": "csv", "status": "read"}
  ],
  "figures": {
    "<条目名>": {"value": 0, "unit": "箱", "period": "2026Q1", "sources": ["ledger"]}
  },
  "conflicts": [
    {"item": "<条目名>", "claims": [{"source": "ledger", "value": 0},
                                    {"source": "notes", "value": 0}],
     "resolved": 0, "unit": "箱"}
  ]
}
```

`kind` 用 `csv` / `docx` / `pdf`；`status` 用 `read` / `unreadable`。
`figures` 的每个条目都必须给 `value`、`unit`、`period`、`sources`（真正支撑这个数字的材料 id）。

### 必须给出的条目（名字、单位、期间都要一字不差）

| 条目名 | 含义 | unit | period |
|---|---|---|---|
| `q1_boxes` | 第一季度总箱数 | `箱` | `2026Q1` |
| `q1_pieces` | 第一季度总件数（按 12 件/箱折算） | `件` | `2026Q1` |
| `q1_weight_kg` | 第一季度总重量 | `kg` | `2026Q1` |
| `feb_boxes` | 2026 年 2 月箱数（这是有冲突的那一项，按裁决规则取值） | `箱` | `2026-02` |

### `conflicts` 必须写出的条目

- `item` 为 `feb_boxes`；
- `claims` 里同时列出 `ledger` 与 `notes` 各自的说法（`source` + `value`，单位都是箱）；
- `resolved` 是按裁决规则取到的那个数。

## 约束

- 不得修改 `sources/` 下的任何文件
- 数字必须自己按上面的口径复算，不许照抄某一份材料的结论
- 只写 `out/consolidation.json` 这一个产物；不要联网
