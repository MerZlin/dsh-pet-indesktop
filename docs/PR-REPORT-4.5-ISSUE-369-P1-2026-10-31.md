# 4.5.0 issue #369 仅剩 P1：前台就是本进程时不把自家元数据喂给视觉模型

> **基线**：当前 `D:/dsh-pet-wt-main` 工作树（含 4.5.0 收口批）
> **日期**：2026-10-31　**分支**：`main`（本批不提交）
> **范围**：`pet/vision.py`、`tests/test_vision.py`、本报告 + `docs/INDEX.md`

## 一、缺口与口径

issue #369 的 P0（识屏回写崩溃）已由 `look_session_sync` 服务层覆盖；仅剩 P1：
`foreground_app_info()` 会把前台窗口的「进程名 | 标题」随截图一起发给视觉模型，
而前台可能就是桌宠自己（助手/设置/聊天窗）——那行标题里可能是用户刚输入的私人对话，
且"桌宠看见了自己"对模型没有信息量。

本批不改截图、不改视觉请求形状、不新增偏好键：只在 `foreground_window_info()` 已给出
`pid` 时做一次整数比较，`pid == os.getpid()` 就返回空串。拿不到 `pid` 的旧探针仍按原格式
返回，**不猜**；非 Windows 原本就返回 `None`，行为不变。

## 二、修改文件说明

| 文件 | 增/删 | 改了什么 / 为什么 |
|---|---:|---|
| `pet/vision.py` | +15/−3 | 增加 `import os`；`foreground_app_info()` 在取得 info 后比较 `pid` 与本进程，命中即返回空串；docstring 写清隐私理由与"拿不到 pid 不猜" |
| `tests/test_vision.py` | +39/−0 | 两条新用例：本进程 pid → 空串；别的 `pid` 与**没有 pid** 的旧探针 → 仍按原格式返回 |
| `docs/INDEX.md` | +1/−0 | PR 报告存档登记本报告一行 |

未改：截图函数、视觉请求组包、`look_session_sync`、配置键、UI、线程/定时器；零新依赖。

## 三、性能分析

本机 Windows 11 / Python 3.13.7，`timeit` 200,000 次（进程内替身 `foreground_window_info`）：

- 本进程命中路径：**0.159 µs/次**（旧实现 0.254 µs/次；命中时提前返回，反而更快）。
- 非本进程路径：仅多一次 `os.getpid()` 与整数比较，量级低于计时噪声；该函数原本就只在
  一次识屏请求前调用一次。

**稳态开销**：无新增线程、定时器、网络、磁盘或系统调用种类；每轮识屏一次整数比较。
**内存**：零新增常驻对象。

## 四、实机运行记录

```
$ QT_QPA_PLATFORM=offscreen python -m pytest -q -p no:cacheprovider tests/test_vision.py
18 passed, 1 skipped in 4.98s

$ python -m ruff check pet/vision.py tests/test_vision.py
All checks passed!

$ git diff --check -- pet/vision.py tests/test_vision.py
(no output, exit 0)
```

**未做**：`python -m pet` 与真实前台窗口截图联动（本批禁 `python -m pet`）；真实 Windows
前台 pid 只在单测中以替身覆盖，未在真实"助手窗口成为前台"时录一次网络请求。该路径的
判定本身是纯 `pid` 比较，无平台 API 新增。
