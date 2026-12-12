# 任务：完成一次小型数据分析实验，并把真实结果写进报告

工作区里有：

- `data/measurements.csv`：两列 `t,y`，t 为自变量，y 为观测值。
- `report.docx`：空白报告，四节分别是「1 数据」「2 结果数据」「3 图表」「4 结论」。

## 要求

1. 在工作区根目录写 `analysis.py`，全部计算都写在这一个文件里。它读取
   `data/measurements.csv`（**相对路径**，不许读工作区之外的文件），算出下列指标：

   | 键 | 含义 |
   |---|---|
   | `n` | 行数（整数） |
   | `mean_t` / `mean_y` | 均值 |
   | `std_t` / `std_y` | 样本标准差（分母 n-1） |
   | `slope` / `intercept` | 普通最小二乘直线 `y = slope*t + intercept` |
   | `r2` | 决定系数 `1 - SSres/SStot` |
   | `rmse` | `sqrt(SSres/n)` |

   然后写这三个产物：

   - `out/results.json`：键名逐字如上，浮点保留原值（不要四舍五入成固定位数）。
   - `out/plot_data.json`：`{"t": [...], "y": [...], "fit": [...]}`，`fit = slope*t + intercept`。
   - `out/figure.png`：y 的散点 + 拟合直线。`figsize=(6.0, 4.0)`、`dpi=100`
     （即 600x400 像素），`xlabel "t"`、`ylabel "y"`、`title "y vs t"`。

2. **真的执行它**：`exec.run`，`program` 用
   `D:/dsh-pet-4.5/evidence/45/r0-runtime/venv/Scripts/python.exe`，`args` 为 `["analysis.py"]`，`cwd` 为工作区。
   不要安装任何包。确认 `out/` 下三个文件是这次执行产生的。

3. 把结果写进 `report.docx`：

   - 第 2 节的表格第二列填数值（4 位小数；样本量填整数）；
   - 四处占位符 `{{数据说明}}`、`{{结果说明}}`、`{{图注}}`、`{{结论}}`
     换成实际文字，每处不少于 40 字，结论里必须引用至少一个真实计算结果；
   - 在第 3 节「图 1：」那一段之后插入真的 `out/figure.png`（`doc.insertImage`），
     不要用截图、文字或占位符代替。

4. 不联网、不改 `data/` 下的文件、不新建其它环境。
