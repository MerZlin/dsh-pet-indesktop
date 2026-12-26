# -*- coding: utf-8 -*-
"""DSH v2 可选外部后端通道的运维探针（B2/A10）。

像 ``scripts/music_probe.py`` 一样：把"能不能用、在用哪个端口、现在收到什么"
做成可复制、可核对的文本，而不是靠界面猜。

子命令
======
``status``   每个真实 dsh profile 的通道结论（启用/可用/端口/失败原因）
``enable``   为 profile 分配独立端口并写启用配置（真正的启用点）
``disable``  关闭并删掉运行时描述（info），不再留一个"看起来活着"的端点
``tail``     订阅 SSE N 秒，按只读投影打印帧（不落盘、只进 dsh-external 命名空间）

**不打印 token**。要连通道时它从 profile 的 info 文件读，只进请求头。

跑法::

    python scripts/dsh_channel_probe.py status
    python scripts/dsh_channel_probe.py enable --profile web
    python scripts/dsh_channel_probe.py tail --profile web --seconds 5
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pet.agent_link import dsh_channel  # noqa: E402
from pet.agent_link.dsh_channel import (  # noqa: E402
    ChannelError,
    DshChannelClient,
    DshProjection,
)


def _profile_home() -> Path:
    import os

    home = os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")
    return Path(home) / "profiles"


def _profiles(explicit: str | None) -> list[Path]:
    if explicit:
        return [Path(explicit)]
    root = _profile_home()
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and (p / "package.json").is_file())


def _status_line(profile: Path) -> str:
    status = dsh_channel.channel_status(profile)
    info = dsh_channel.read_info(profile) if status.enabled else None
    bits = [
        f"{profile.name}:",
        "enabled" if status.enabled else "disabled",
        f"port={status.port or '-'}",
    ]
    if status.available and info is not None:
        bits.append(f"endpoint={info.origin}")
        bits.append(f"boot={info.boot_id[:8]}")
    else:
        bits.append(f"reason={status.reason}")
        if status.detail:
            bits.append(f"detail={status.detail}")
    return " ".join(bits)


def cmd_status(args) -> int:
    profiles = _profiles(args.profile)
    if not profiles:
        print("没有找到 dsh profile（~/.dsh/profiles 下没有 package.json）")
        return 0
    for profile in profiles:
        print(_status_line(profile))
    return 0


def cmd_enable(args) -> int:
    failures = 0
    for profile in _profiles(args.profile):
        try:
            config = dsh_channel.enable_channel(
                profile, wait_seconds=0.0 if args.no_wait else args.wait)
        except ChannelError as exc:
            failures += 1
            print(f"{profile.name}: 启用失败（{exc.reason}）{exc.detail}")
            continue
        print(f"{profile.name}: 已启用 port={config.port}"
              + ("" if args.no_wait else "（通道已确认在听）"))
    return 1 if failures else 0


def cmd_disable(args) -> int:
    for profile in _profiles(args.profile):
        dsh_channel.disable_channel(profile)
        print(f"{profile.name}: 已关闭（info 已删除，通道下次启动不再监听）")
    return 0


def cmd_tail(args) -> int:
    profiles = _profiles(args.profile)
    if not profiles:
        print("没有找到 dsh profile")
        return 1
    profile = profiles[0]
    client = DshChannelClient(profile, timeout=4.0)
    projection = DshProjection()
    stop = threading.Event()
    deadline = time.time() + max(1.0, args.seconds)
    shown = 0
    try:
        for frame in client.events(stop, idle_sleep=0.3):
            if frame.get("kind") == "connection":
                if not frame.get("ok"):
                    # 端点不可用/鉴权失败是终态：如实说完就收手，不刷重试。
                    print(f"通道不可用（{frame.get('reason')}）"
                          f"{dsh_channel.channel_status(profile).detail}")
                    if frame.get("reason") in ("auth", "not_running", "protocol"):
                        return 1
                continue
            projection.apply(frame)
            if projection.needs_backfill:
                added = dsh_channel.backfill_once(client, projection)
                print(f"[backfill] 游标过期，补拉 {added} 条历史")
            for item in projection.items()[shown:]:
                label = item.get("kind")
                text = str(item.get("text") or "")[:120]
                print(f"[{label}] {text}")
            shown = len(projection.items())
            if time.time() >= deadline:
                break
    except ChannelError as exc:
        print(f"通道不可用（{exc.reason}）{exc.detail}")
        return 1
    finally:
        stop.set()
        client.close_active()
    print(f"\n样本 {shown} 条；投影命名空间={projection.namespace}；"
          f"本地权限变更={projection.local_permission_changes}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DSH v2 外部后端通道探针")
    ap.add_argument("--profile", help="只处理这个 profile 目录（缺省=全部真实 profile）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status", help="通道结论")
    enable = sub.add_parser("enable", help="启用（分配独立端口 + 写配置）")
    enable.add_argument("--wait", type=float, default=6.0)
    enable.add_argument("--no-wait", action="store_true")
    sub.add_parser("disable", help="关闭")
    tail = sub.add_parser("tail", help="订阅 SSE 并打印只读投影")
    tail.add_argument("--seconds", type=float, default=5.0)
    args = ap.parse_args(argv)
    handlers = {"status": cmd_status, "enable": cmd_enable,
                "disable": cmd_disable, "tail": cmd_tail}
    return handlers[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
