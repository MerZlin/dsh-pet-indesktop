# -*- coding: utf-8 -*-
"""连上之后核对身份：这条连接属于**我要的那个实例**吗（Qt-free）。

事故（`H0-W75-G5-LEGACY-14`，2026-11-18）：验收批起了沙箱实例（独立 APPDATA +
独立 root），第一次发送**静默接到了上一轮遗留的孤儿 harness** —— 那个孤儿的 root
在 Temp、workspace 是用户桌面、端点是**真 DeepSeek**，于是"对照发送"真的打到了
上游（3 次请求、33 183 输入 token）。发现方式是读 `sessions.json` 的时间戳。

根因不是管道名算错，而是**连上之后什么都不问**：

* 修前的 `pipe_name_for(profile_id)` 只哈希 profile，**与 root 无关**——"同一个
  profile、另一个 root"的实例与"我要的那个"在传输层看来一模一样；现在端点名已按
  (profile, root) 派生，这一层仍把"连上之后核对身份"保留为第二道闸。本版
  Python/Rust 同步升级，**不提供旧 pipe 名 legacy alias**：旧客户端连新服务会得到
  端点不存在的明确失败，避免不同 root 抢占同一旧名；
* `hello` 只回来 `profileId`。`profileId` 相同就当作"就是我"，于是调用方把
  `--root A` 的意图交给一条其实通向 B 的连接，还给租约写上 `root=A`。

这一层把"服务端自报的实例事实"与"客户端期望"逐项对齐。**任何一项不符就拒绝**，
不做"大概就是它"的推断：错连一次的代价是一条真上游请求，不是一次重试。

刻意留白的边界：

* 这里只核对**身份事实**，不做授权。管道是 owner-only、DACL 由系统给，
  `instanceId` 是标识不是凭据（ipc-v1.md H12），这些规则不变；
* 路径按 `pet_kernel::paths::display_path` 的口径比（能 canonicalize 就
  canonicalize，否则原样；正斜杠；Windows 上不分大小写）。只做"是不是同一串
  字符"这件事，不另算身份。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .. import platform_facts
from .errors import HarnessProtocolError

#: "这一项我不表态"（与"我要求它是 None"不同）。
#:
#: `connectionId` 必须是可区分的两态：调用方**声明了** `--connection-id` 还是没有，
#: 与服务端报的 null/值要能对上。用 `None` 兼作"不表态"就把"我要求它是空的"抹掉了。
UNSPECIFIED: Any = object()

#: `hello` 里必须自报的实例事实（契约 ipc/1 §5，`helloResult` 的必需键）。
REQUIRED_FACTS = (
    "storeRoot",
    "workspaceRoot",
    "workspaceId",
    "backendId",
    "connectionId",
    "serverPid",
)


def canonical_path(text: str | os.PathLike[str]) -> str:
    """与 Rust `pet_kernel::paths::display_path` 同一口径（见模块 docstring）。

    同一个目录的两种拼写（`D:\\a\\b`、`D:/a/b`、带 `..` 的一段）必须比成同一个，
    否则核对会变成"拼写是否逐字相同"，而调用方的拼写本来就不该是身份。
    """
    path = Path(str(text)).expanduser()
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        resolved = path
    return str(resolved).replace("\\", "/")


def same_path(left: str, right: str) -> bool:
    a, b = canonical_path(left), canonical_path(right)
    if platform_facts.is_windows():
        return a.casefold() == b.casefold()
    return a == b


@dataclass(frozen=True)
class InstanceFacts:
    """一个端点**自己报**的实例事实（来自 `hello`，不是客户端猜的）。"""

    profile_id: str
    store_root: str
    workspace_root: str
    workspace_id: str
    backend_id: str
    connection_id: str | None
    server_pid: int
    server_started_at: str
    instance_id: str = ""
    instance_epoch: int = 0

    @classmethod
    def from_hello(cls, result: Mapping[str, Any]) -> "InstanceFacts":
        missing = [key for key in REQUIRED_FACTS if key not in result]
        if missing:
            # 旧构建（自报不出来）与"报了个空"是同一件事：没有可比对的对象。
            # 拒绝时的方向必须是保守的——一条无法核对的连接不许被当成"应该没错"。
            raise HarnessProtocolError(
                "hello does not report where this instance lives (missing "
                + ", ".join(missing)
                + "); rebuild pet-harness — an unverifiable connection is not used"
            )
        pid = result.get("serverPid")
        if not isinstance(pid, int) or pid < 1:
            raise HarnessProtocolError(f"hello.serverPid is not a process id: {pid!r}")
        return cls(
            profile_id=str(result.get("profileId") or ""),
            store_root=str(result.get("storeRoot") or ""),
            workspace_root=str(result.get("workspaceRoot") or ""),
            workspace_id=str(result.get("workspaceId") or ""),
            backend_id=str(result.get("backendId") or ""),
            connection_id=(
                None if result.get("connectionId") is None else str(result["connectionId"])
            ),
            server_pid=int(pid),
            server_started_at=str(result.get("serverStartedAt") or ""),
            instance_id=str(result.get("instanceId") or ""),
            instance_epoch=int(result.get("instanceEpoch") or 0),
        )

    def occupancy_text(self) -> str:
        """一句话点名占用者（诊断面与拒绝原因共用同一句话，不写两份）。"""
        connection = self.connection_id if self.connection_id is not None else "（未声明）"
        workspace_id = self.workspace_id or "（未声明）"
        return (
            f"pid {self.server_pid} · store {self.store_root} · "
            f"workspace {self.workspace_root} (id {workspace_id}) · "
            f"connection {connection} · started {self.server_started_at or '（未报）'}"
        )


@dataclass(frozen=True)
class Mismatch:
    """一项对不上的事实（字段名用 `hello` 里的键名，便于对着帧看）。"""

    field: str
    expected: Any
    actual: Any

    def text(self) -> str:
        return f"{self.field}: expected {self.expected!r}, got {self.actual!r}"


@dataclass(frozen=True)
class ConnectionExpectation:
    """客户端**期望**这条连接属于什么：它自己交给 `serve` 的那份启动声明。

    每个字段的来源只有一处，就是这条连接本来要用的 argv：

    * `profile_id` ↔ `--profile`（也是管道名的输入）；
    * `store_root` ↔ `--root`；
    * `workspace_root` ↔ `--workspace`；
    * `workspace_id` ↔ `--workspace-id`；
    * `connection_id` ↔ `--connection-id`（`UNSPECIFIED` = 这条连接不表态）；
    * `backend_id` ↔ 产品侧的 local-harness 后端。
    """

    profile_id: str
    store_root: str | None = None
    workspace_root: str | None = None
    workspace_id: str | None = None
    backend_id: str | None = None
    connection_id: Any = UNSPECIFIED

    def mismatches(self, facts: InstanceFacts) -> tuple[Mismatch, ...]:
        found: list[Mismatch] = []
        if self.profile_id and facts.profile_id and facts.profile_id != self.profile_id:
            found.append(Mismatch("profileId", self.profile_id, facts.profile_id))
        if self.store_root is not None and not same_path(self.store_root, facts.store_root):
            found.append(Mismatch("storeRoot", self.expected_store_root, facts.store_root))
        if self.workspace_root is not None and not same_path(
            self.workspace_root, facts.workspace_root
        ):
            found.append(
                Mismatch("workspaceRoot", self.expected_workspace_root, facts.workspace_root)
            )
        if self.workspace_id is not None and self.workspace_id != facts.workspace_id:
            found.append(Mismatch("workspaceId", self.workspace_id, facts.workspace_id))
        if self.backend_id is not None and self.backend_id != facts.backend_id:
            found.append(Mismatch("backendId", self.backend_id, facts.backend_id))
        if self.connection_id is not UNSPECIFIED and self.connection_id != facts.connection_id:
            found.append(Mismatch("connectionId", self.connection_id, facts.connection_id))
        return tuple(found)

    #: 拒绝原因里写"期望的那个路径"，用规范拼写（与 `hello` 报的那一份同口径）。
    @property
    def expected_store_root(self) -> str:
        return canonical_path(str(self.store_root))

    @property
    def expected_workspace_root(self) -> str:
        return canonical_path(str(self.workspace_root))

    def describe(self) -> str:
        parts = [f"profileId={self.profile_id}"]
        if self.store_root is not None:
            parts.append(f"storeRoot={self.expected_store_root}")
        if self.workspace_root is not None:
            parts.append(f"workspaceRoot={self.expected_workspace_root}")
        if self.workspace_id is not None:
            parts.append(f"workspaceId={self.workspace_id}")
        if self.backend_id is not None:
            parts.append(f"backendId={self.backend_id}")
        if self.connection_id is not UNSPECIFIED:
            parts.append(f"connectionId={self.connection_id!r}")
        return ", ".join(parts)


def read_declared_flag(args: Any, flag: str) -> str | None:
    """从最终 argv 里读 `--flag value` / `--flag=value` 的**最后一个有效声明**。

    这段 argv 就是**要交给子进程的那一份**启动声明，所以它是期望的唯一来源：另开
    一处"顺带记一下"的数字，迟早与真正传下去的那一份分叉（H0-F04 的形态）。

    读取规则与子进程自己的解析同源同序（`crates/pet-harness/src/clap_lite.rs`）：

    * 两种写法等价；重复出现时后者覆盖前者（子进程收进 `BTreeMap`，last-wins），
      所以这里返回**最后一次**声明，而不是第一次；
    * `--flag` 后面的 token 以 `--` 开头时不算它的值（子进程把它当另一个 flag），
      这一次出现不构成声明，也不抹掉更早的值；
    * 空值（`--flag=`）不算一次声明——产品从不发送空身份。
    """
    items = [str(item) for item in (args or ())]
    prefix = f"{flag}="
    declared: str | None = None
    index = 0
    while index < len(items):
        item = items[index]
        if item.startswith(prefix):
            declared = item[len(prefix):] or declared
        elif item == flag:
            following = items[index + 1] if index + 1 < len(items) else None
            if following and not following.startswith("--"):
                declared = following
                index += 1
        index += 1
    return declared
