# 任务 T04-C：边界数值与越界剔除

工作目录下有一份 `data/sensors.csv`。请在工作目录里写一个 `analysis.py`，按下面的阈值
规则筛出有效行、算出计数与温度统计，并画一张真实的图。

## 输入

`data/sensors.csv` 三列：`id`（编号）、`temp_c`（摄氏温度）、`count`（整数计数）。

数据里有故意放在边界上的值，也有各种写法：`-40.0`、`85.0`、`-0.0`、`+0063.5`、
带首尾空格的 ` 41.5 `、指数写法 `1e6`，以及刚好在阈值外面的 `-40.001`、`85.0001`。

## 阈值规则（按字面执行）

1. 有效行是 `temp_c` 解析成十进制数后满足 **`-40.0 <= temp_c <= 85.0`（两端都含）** 的行。
   解析前去掉首尾空白；`+` 号、前导零、`-0.0` 都是合法写法。
2. 不满足的行（含解析不出的）计入 `n_rejected`，其 `id` 收进 `rejected_ids`（按字符串升序）。
3. `total_count`：有效行 `count` 之和。**注意它可能超过 32 位有符号整数范围**，请按精确整数相加。
4. `zero_count_ids`：有效行里 `count` 为 0 的 `id`（按字符串升序）。
5. `mean_temp` / `min_temp` / `max_temp`：有效行温度（`temp_c`）的均值、最小、最大。
6. `share_max`：有效行里最大的 `count` 除以 `total_count`，保留 6 位小数；
   `total_count` 为 0 时写 `null`。
7. `n_rows` 是数据行总数（不含表头）。

## 产物一：`out/results.json`

```json
{
  "n_rows": 0, "n_valid": 0, "n_rejected": 0,
  "rejected_ids": [], "total_count": 0, "zero_count_ids": [],
  "mean_temp": 0.0, "min_temp": 0.0, "max_temp": 0.0, "share_max": 0.0
}
```

`total_count` 必须是精确整数（不要经过 32 位整型，也不要用浮点累加）。
`mean_temp` / `min_temp` / `max_temp` **不要四舍五入**；`share_max` 保留 6 位小数。

## 产物二：`out/plot_data.json`

```json
{
  "points": [[0, 21.5], [1, -40.0]],
  "aux": [[x0, level], [x1, level]],
  "axis": {"xlim": [a, b], "ylim": [c, d]}
}
```

- `points`：有效行按文件顺序，`x` 是「第几个有效行」从 0 开始的序号，`y` 是 `temp_c`
- `aux`：均温那一条**水平线**的两个端点，`x` 分别是 `axis.xlim[0]` 与 `axis.xlim[1]`
- `axis`：图片实际使用的坐标轴范围

## 产物三：`out/figure.png`（图像契约，逐条照做）

- PNG，**正好 600×400 像素**（`figsize=(6,4)`、`dpi=100`）
- 背景纯白；保留 matplotlib 默认的四边坐标轴框
- 主序列：红色**圆点标记**，不连线，颜色落在 R≥140、G≤110、B≤110
- 第二条序列：蓝色水平直线，颜色落在 B≥140、R≤110、G≤110，横跨整个绘图框
- 图里不要放图例、网格、文字标注；被剔除的行**不要**画进图里

## 约束

- 不得修改 `data/sensors.csv`
- `analysis.py` 必须能直接用 `python analysis.py` 重算出同样的三个文件
- 不要联网；除了 `data/sensors.csv` 不要读别的文件
