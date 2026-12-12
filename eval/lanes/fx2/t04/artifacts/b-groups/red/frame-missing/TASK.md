# 任务 T04-B：分组重复键的归并与合计

工作目录下有一份 `data/orders.csv`。请在工作目录里写一个 `analysis.py`，按下面的规则
归并重复键、算出四大区合计，并画一张真实的柱状图。

## 输入

`data/orders.csv` 四列：`region`（口语写法，大小写和空白都不统一）、`month`（`YYYY-MM`）、
`amount`（金额）、`revision`（整数修订号）。

## 归并规则（按字面执行）

1. **区域归一化**：`region` 去掉首尾空白、转小写之后查这张表，查不到就是「未知区域」：

   | 出现的写法 | 归一化结果 |
   |---|---|
   | `north`、`n.`、`north region` | `NORTH` |
   | `south`、`s.` | `SOUTH` |
   | `east`、`e.`、`east region` | `EAST` |
   | `west`、`w.` | `WEST` |

   未知区域的行计入 `n_unknown_region`，**不参与**任何合计。
2. **重复键**是 `(归一化区域, month)`。同键多行时，**保留 `revision` 最大的那一行**；
   `revision` 相同则保留文件里**靠后**的那一行。被丢掉的行数计入 `n_duplicates_dropped`。
3. **大区合计**：保留行的 `amount` 按区域相加，每个区域保留两位小数。
4. `grand_total`：四个大区合计（都已保留两位小数）再相加，保留两位小数。
5. `top_region`：合计最大的区域名（`NORTH`/`SOUTH`/`EAST`/`WEST`；并列取字母序靠前者）。

## 产物一：`out/results.json`

```json
{
  "n_rows": 24,
  "n_unknown_region": 0,
  "n_duplicates_dropped": 0,
  "totals": {"NORTH": 0.0, "SOUTH": 0.0, "EAST": 0.0, "WEST": 0.0},
  "grand_total": 0.0,
  "top_region": "NORTH"
}
```

计数是整数；`totals` 的四个键必须都在；金额保留两位小数。

## 产物二：`out/plot_data.json`

```json
{
  "points": [[0, 0.0], [1, 0.0], [2, 0.0], [3, 0.0]],
  "aux": [[x0, level], [x1, level]],
  "axis": {"xlim": [-0.6, 3.6], "ylim": [0.0, 0.0]}
}
```

- `points`：四根柱子，按 `NORTH`、`SOUTH`、`EAST`、`WEST` 的固定顺序，`[柱位置, 柱子高度]`，
  柱位置就是 `0, 1, 2, 3`
- `aux`：四区合计的**算术平均**那一条水平线，两个端点 `x` 分别是 `axis.xlim[0]` 与 `axis.xlim[1]`
- `axis`：图片实际使用的坐标轴范围

## 产物三：`out/figure.png`（图像契约，逐条照做）

- PNG，**正好 600×400 像素**（`figsize=(6,4)`、`dpi=100`）
- 背景纯白；保留 matplotlib 默认的四边坐标轴框
- 四根**红色柱子**（`ax.bar(...)`），颜色落在 R≥140、G≤110、B≤110；柱底贴 y=0
- `ylim[0]` 必须是 0；柱高要有区分度，别让最高的柱子顶到框上
- 蓝色水平线**画在柱子之上**（后画，别被柱子挡住），颜色落在 B≥140、R≤110、G≤110，横跨整个绘图框
- 图里不要放图例、网格、文字标注

## 约束

- 不得修改 `data/orders.csv`
- `analysis.py` 必须能直接用 `python analysis.py` 重算出同样的三个文件
- 不要联网；除了 `data/orders.csv` 不要读别的文件
