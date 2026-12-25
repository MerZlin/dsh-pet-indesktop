# PR 报告：Node 子进程输出固定按 UTF-8 解码（issue #410）

> **基线**：`34d810b1`
> **分支**：`fix/node-subprocess-utf8`　**日期**：`2026-12-25`
> **范围**：5 个文件（实现 2、测试 1、文档 2）
> **关联**：issue #410

## 一、核心特性

`subprocess` 文本模式未指定 `encoding` 时按 locale 解码，中文 Windows 上是 GBK；Node 系
子进程输出 UTF-8，遇到非 ASCII 时 `_readerthread` 抛 `UnicodeDecodeError`，调用方拿到
`stdout is None`。本改动给 5 处 Node 系调用显式加 `encoding="utf-8", errors="replace"`。

**红线 / 不变量**：`powershell` / `taskkill` 三处仍按 locale 解码（它们输出走控制台代码页）。

## 二、修改文件说明

### 实现

| 文件 | 增删 | 改动意图 |
|---|---|---|
| `pet/agent_link/__init__.py` | +3 / −2 | `_pnpm_cli` 的 `npm install -g pnpm`、`_run_pnpm` 固定 UTF-8 |
| `pet/harness_launcher.py` | +4 / −2 | `_dsh_version`、`_probe_no_open`、`_npm_global_roots` 固定 UTF-8 |

### 测试

| 文件 | 增删 | 覆盖 |
|---|---|---|
| `tests/test_subprocess_node_encoding.py` | 新增 | 5 处调用点各一条：真实子进程写 UTF-8，locale 编码换成 GBK |

### 文档

本报告与 `docs/INDEX.md` 的一行登记。

### 未改动

`powershell` / `taskkill` 调用；`scripts/`、`tools/` 下的开发脚本。issue 建议的 AST 静态红线
没有加：行为用例已覆盖这 5 处，是否引入全仓规则留给维护者决定。

## 三、实现要点

`errors="replace"`：个别非法字节只影响那一个字符，不再让整个 `stdout` 丢失。
测试通过替换 `subprocess._text_encoding`（CPython 内部函数）模拟 GBK locale。

## 四、性能分析

**方法**：`subprocess.run([node, "-e", "console.log(1)"], capture_output=True, text=True)`，
带与不带新参数各 30 次。环境：Windows 11 / Python 3.12.10 / Node v24.14.1。

| 指标 | 实测（中位数，最小–最大） | 归属 |
|---|---|---|
| 不带 `encoding` | 61.6 ms（52.8–68.9） | 既有 |
| 带 `encoding="utf-8"` | 56.9 ms（51.1–65.6） | 本改动 |

**结论**：① 两组区间重叠，差异在进程启动抖动之内；② 没有新增路径，只换了解码器；
③ 没有新增系统调用 / 网络 / 磁盘 / 线程；④ 内存与缓存无变化。

## 五、实机运行记录

本机是英文 Windows（locale `cp1252`），不是中文系统；GBK 是在进程内替换 locale 编码得到的。
子进程是真实的 Node v24.14.1。

- **根因现场复现**（旧参数，`console.log('→ 依赖安装完成')`）：

```
UnicodeDecodeError: 'gbk' codec can't decode byte 0x92 in position 2: illegal multibyte sequence
old kwargs: 0 None
```

- **新参数**：`new kwargs: 0 '→ 依赖安装完成\n'`
- **真实 pnpm 经产品函数**：`_run_pnpm(tmp, "--version")` → `(0, '12.21.0\n')`
- **未做**：没有在中文 Windows 上跑桌宠本体，也没有装 `dsh`。

## 六、测试与验证

- 改动前：`pytest tests/test_subprocess_node_encoding.py` → 5 failed。
- 改动后：同一文件 5 passed。
- `pytest tests/test_subprocess_node_encoding.py tests/test_agent_link*.py tests/test_harness*.py tests/test_architecture.py`
  （`QT_QPA_PLATFORM=offscreen`）→ 436 passed, 1 skipped。
- `ruff check pet tests/test_subprocess_node_encoding.py` 通过。
- 全量套件未跑：改动只是两个模块里的子进程解码参数，接口、持久化数据、生命周期与平台分支不变。

## 七、已知限制与后续

issue 里运行期那次异常的确切调用点没有定位到（报告者同样如此）。

## 八、风险与回滚

若某个 Node 系命令经 `.cmd` 包装后由 `cmd.exe` 自己输出本地化错误文本，该文本会显示为替换
字符（返回码不受影响）。回滚：还原本提交即可。
