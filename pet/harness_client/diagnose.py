# -*- coding: utf-8 -*-
"""诊断面：**这个 profile 的端点现在是谁占着**（Qt-free，可在命令行跑）。

为什么要这个东西：事故（`H0-W75-G5-LEGACY-14`）是**读 `sessions.json` 的时间戳**
才发现的——01:35 而不是本次。也就是说"连错了实例"这件事当时没有任何可核对的
面：管道名只由 profile 派生，状态文件可能属于上一个占用者，`hello` 里没有任何
"我在哪"的事实。下一个人要能在**发送之前**问出这一句：

    python -m pet.harness_client.diagnose profile:local

它做的事只有一件：连上这个 profile 的端点、走一次 `hello`、把服务端自报的实例
事实打出来（root / workspace / pid / 启动时间 / connectionId）。**不写任何东西**，
不 attach、不提交、不发 ping。

读不到就是读不到：端口没人监听时报 `occupied=false` 并给出原因，绝不猜一个主人。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .client import HarnessClient
from .errors import HarnessClientError
from .transport import NamedPipeTransport


def default_store_root() -> Path | None:
    """产品默认 store 根（`<config.dir>/harness/store`，或配置里的 `assistant_harness_root`）。

    只读配置文件、不构造 `Config`（诊断不写任何东西、也不跑配置迁移）。推导不出来
    时返回 None，退回按 profile 单独派生的旧端点名。
    """
    try:
        from .. import config as config_mod

        data_dir = config_mod._default_base() / config_mod.APP_DIR_NAME
        override = ""
        try:
            document = json.loads((data_dir / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            document = {}
        if isinstance(document, dict):
            override = str(document.get("assistant_harness_root") or "").strip()
        if override:
            return Path(override).expanduser()
        return data_dir / "harness" / "store"
    except Exception:  # noqa: BLE001 - 推导不出来就退回旧口径
        return None


def describe_endpoint(profile_id: str, *, timeout: float = 1.0,
                      store_root=None) -> dict[str, Any]:
    """`profile_id` 的端点占用者是谁（只读，一次 `hello`）。

    返回的字典形状是稳定的（诊断输出与断言共用同一份）：

    * `occupied`：这个 profile 现在有没有端点在监听；
    * `storeRoot` / `workspaceRoot` / `workspaceId` / `backendId` / `connectionId` /
      `serverPid` / `serverStartedAt` / `instanceId` / `instanceEpoch`：服务端自报；
    * `summary`：一句人话，点名占用者；`reason`：读不到时的原因。

    `store_root` 不给时按产品默认 store 根推导（`--root` 的默认口径）；推导不出来
    才退回旧端点名。这里**刻意**不给 `HarnessClient` 传 `expect`：诊断要回答的是
    "现在是谁"，而不是"是不是我要的"。核对是使用方的责任（`HarnessSupervisor`）。
    """
    if store_root is None:
        store_root = default_store_root()
    transport = NamedPipeTransport(
        profile_id, store_root=store_root, connect_timeout=float(timeout))
    try:
        transport.start()
    except HarnessClientError as error:
        return {
            "profileId": profile_id,
            "occupied": False,
            "reason": f"这个 profile 目前没有端点在监听（{error}）",
            "summary": f"profile {profile_id}: 没有占用者",
        }
    client = HarnessClient(transport, profile_id=profile_id, request_timeout=float(timeout))
    try:
        client.start()
        hello = client.hello
        facts = getattr(hello, "instance_facts", None)
        if facts is None:
            # 旧构建（这次修复之前编出来的 `pet-harness`）：它自报不出来自己在哪。
            # 仍然把帧里有的东西报出来——`serverStartedAt` 就够回答"是不是上一轮那个"
            # （事故当时正是靠 `sessions.json` 的时间戳才发现的）。
            raw = dict(getattr(hello, "raw", {}) or {})
            reason = (
                "端点应答了 hello，但它没有自报实例事实（storeRoot/workspaceRoot/pid）"
                "——这是一份旧构建，无法证明它是哪个 root；请重建 pet-harness"
            )
            return {
                "profileId": profile_id,
                "occupied": True,
                "reason": reason,
                "storeRoot": "",
                "workspaceRoot": "",
                "workspaceId": "",
                "backendId": "",
                "connectionId": None,
                "pid": None,
                "serverPid": None,
                "serverStartedAt": str(raw.get("serverStartedAt") or ""),
                "instanceId": str(raw.get("instanceId") or ""),
                "instanceEpoch": int(raw.get("instanceEpoch") or 0),
                "summary": (
                    f"profile {profile_id} 被占用，但占用者是旧构建（不报 root/pid），"
                    f"startedAt={raw.get('serverStartedAt') or '（未报）'} "
                    f"instanceId={raw.get('instanceId') or '（未报）'}"
                ),
            }
        summary = f"profile {profile_id} 被占用：{facts.occupancy_text()}"
        return {
            "profileId": profile_id,
            "occupied": True,
            "reason": "",
            "storeRoot": facts.store_root,
            "workspaceRoot": facts.workspace_root,
            "workspaceId": facts.workspace_id,
            "backendId": facts.backend_id,
            "connectionId": facts.connection_id,
            "pid": facts.server_pid,
            "serverPid": facts.server_pid,
            "serverStartedAt": facts.server_started_at,
            "instanceId": facts.instance_id,
            "instanceEpoch": facts.instance_epoch,
            "summary": summary,
        }
    finally:
        client.close()


def main(argv: list[str] | None = None) -> int:
    """`python -m pet.harness_client.diagnose <profileId> [--root DIR] [--timeout S] [--json]`."""
    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    timeout = 1.0
    if "--timeout" in args:
        index = args.index("--timeout")
        try:
            timeout = float(args[index + 1])
        except (IndexError, ValueError):
            print("--timeout needs a number of seconds", file=sys.stderr)
            return 2
        del args[index:index + 2]
    store_root = None
    if "--root" in args:
        index = args.index("--root")
        if index + 1 >= len(args):
            print("--root needs a directory", file=sys.stderr)
            return 2
        store_root = args[index + 1]
        del args[index:index + 2]
    rest = [item for item in args if item != "--json"]
    if len(rest) != 1:
        print("usage: python -m pet.harness_client.diagnose <profileId> "
              "[--root DIR] [--timeout S] [--json]", file=sys.stderr)
        return 2
    report = describe_endpoint(rest[0], timeout=timeout, store_root=store_root)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif report["occupied"]:
        print(report["summary"])
        if report.get("reason"):
            print(f"  注意          : {report['reason']}")
        print(f"  pid           : {report['serverPid'] if report['serverPid'] else '（未报）'}")
        print(f"  storeRoot     : {report['storeRoot'] or '（未报）'}")
        print(f"  workspaceRoot : {report['workspaceRoot'] or '（未报）'}")
        print(f"  workspaceId   : {report['workspaceId'] or '（未声明）'}")
        print(f"  connectionId  : {report['connectionId'] or '（未声明）'}")
        print(f"  backendId     : {report['backendId'] or '（未报）'}")
        print(f"  instanceId    : {report['instanceId']} (epoch {report['instanceEpoch']})")
        print(f"  startedAt     : {report['serverStartedAt'] or '（未报）'}")
    else:
        print(report["reason"])
    # 0 = 报告已产出（有人占着 / 没人占着都算回答了这个问句）；2 = 用法错误。
    # 用"有没有占用者"当退出码会让 `if ! diagnose ...` 读成"没有占用者"是失败。
    return 0


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    raise SystemExit(main())
