# -*- coding: utf-8 -*-
"""识别探针：命令行版「识别诊断」（排障与实机验收用，不进产品运行时）。

（4.5 D4.5-B1 从作者线 ``scripts/music_probe.py`` 移植，改用我方证据集：
``pet.music.detect`` 的判定/峰值/逐进程音频会话缓存 + ``now_playing`` 的会话事实
+ ``pet.music.diagnostics`` 的同一份渲染。）

为什么要有它：用户报「不唱歌 / 歌词不对」时，光看界面只知道"没唱"。这个脚本与
设置页的「识别诊断」按钮走**同一份编排与同一份格式**（``diagnostics.collect`` /
``diagnostics.render``），在终端逐拍打印，便于把"哪一层没看到"直接贴进报告。

用法::

    python scripts/music_probe.py                       # 15 秒，只看判定变化
    python scripts/music_probe.py --all                 # 每拍都打印
    python scripts/music_probe.py --seconds 30 --interval 1
    python scripts/music_probe.py --title-format "%artist% - %title%"
    python scripts/music_probe.py --profile             # 顺带打采集耗时

只读系统信息：不联网、不落盘、不改任何配置。它**不会**新增采样线程——逐进程会话
与端点峰值都来自唱歌链路已经在跑的音频探针（``detect`` 的那一条线程）。
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pet.music import diagnostics as music_diagnostics  # noqa: E402


def _decision_key(report) -> tuple:
    """判定变化的最小标识（默认只在它变的时候打印）。"""
    return (report.status, report.audio_state, report.session_state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="音乐识别探针（只读）")
    parser.add_argument("--seconds", type=float, default=15.0, help="总时长（秒），默认 15")
    parser.add_argument("--interval", type=float, default=1.0, help="采样间隔（秒），默认 1")
    parser.add_argument(
        "--all", action="store_true", help="每拍都打印（默认只在判定变化时打印）"
    )
    parser.add_argument("--title-format", default="", help="窗口标题格式串（同设置页）")
    parser.add_argument("--profile", action="store_true", help="打印采集耗时（毫秒）")
    args = parser.parse_args(argv)

    interval = max(0.2, float(args.interval))
    deadline = time.monotonic() + max(interval, float(args.seconds))
    last_key = None
    timings: list[float] = []
    ticks = 0

    print(f"[probe] 平台={sys.platform} 间隔={interval:g}s 时长={args.seconds:g}s")
    while time.monotonic() < deadline:
        started = time.perf_counter()
        report = music_diagnostics.collect(title_format=args.title_format)
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        timings.append(elapsed_ms)
        ticks += 1

        key = _decision_key(report)
        if args.all or key != last_key:
            stamp = time.strftime("%H:%M:%S")
            print(f"\n===== {stamp} 第 {ticks} 拍（采集 {elapsed_ms:.1f}ms）=====")
            print(music_diagnostics.render(report))
            last_key = key
        time.sleep(interval)

    if args.profile and timings:
        ordered = sorted(timings)
        print(
            "\n[profile] 采集耗时 ms："
            f"median={statistics.median(timings):.2f} "
            f"p95={ordered[max(0, int(len(ordered) * 0.95) - 1)]:.2f} "
            f"max={max(ordered):.2f} n={len(ordered)}"
        )
    print("\n[probe] 结束（本工具只读，未修改任何配置）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
