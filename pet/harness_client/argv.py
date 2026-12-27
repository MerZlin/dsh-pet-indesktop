# -*- coding: utf-8 -*-
"""`pet-harness serve` 的启动命令：**一个**装配点（B1）。

两个传输形态起的都是同一个子命令，真正的差别只有两处：

* `--stdio`：stdio 档自己说"帧走 stdin/stdout"；管道档不说，连接由端点名决定；
* `--profile`：管道档**必选**（端点名 = `pipe_name_for(profile, root)`），stdio 档可省
  （一个 store 根只有一个服务，连的是哪个进程由进程本身标识）。

其余每一条 flag 的名字、取值来源、相对顺序都只有这一份实现。以前
`StdioTransport.argv()` 与 `HarnessSupervisor._spawn_and_attach` 各拼一遍，两边的
差别只能靠人眼比对；而"少一个 flag / 顺序换了"在真机上只表现为"起不来"或"起了
另一个实例"——两种症状都不指向那行代码。

**这里不判定 `--script` 与 `--provider` 的互斥**：那是调用方的事实（`HarnessAssistant`
按"显式 argv > 脚本 provider > 设置里的 provider"只放一段，见 `harness_session`）。
在这一层再造一条判定就会有两个真源，而两层判据不一致时，先响的是子进程。
`extra` 是调用方给的那一段（provider / 模型能力 / 工作区身份 / 档位），原样追加在
最后，一个字节都不重排：`serve` 的解析按名字取值，位置没有语义，但**顺序变了就不是
既有那条命令**了。
"""
from __future__ import annotations

from pathlib import Path
from typing import Sequence

SERVE_COMMAND = "serve"
STDIO_FLAG = "--stdio"
ROOT_FLAG = "--root"
PROFILE_FLAG = "--profile"
WORKSPACE_FLAG = "--workspace"
SCRIPT_FLAG = "--script"
APPROVAL_FLAG = "--approval"


def serve_argv(
    binary: str | Path,
    root: str | Path,
    *,
    profile: str | None = None,
    workspace: str | Path | None = None,
    script: str | Path | None = None,
    approval: str | None = None,
    extra: Sequence[str] = (),
    stdio: bool = False,
) -> list[str]:
    """`<binary> serve [--stdio] --root <root> [--profile <id>] [--workspace <dir>]
    [--script <file>] [--approval <mode>] <extra...>`。

    每种形态产出的那串字与合批之前逐字节相同（合批前两处各有一份实现，顺序也各是
    那一份的顺序；这里保留的是它们本来一致的那一种）：

    * `--root` 紧跟子命令（`--stdio` 在两者之间，它修饰的是子命令不是根）；
    * `--profile` 在 `--root` 之后、其余可选 flag 之前；
    * 可选 flag 一律"有值才出现"，空串 / `None` 等同于没说过——`serve` 那边不带
      这个参数与带一个空值不是一回事（`--workspace ""` 是一个工作区，不是没有）；
    * `extra` 整段在最后，逐项 `str()`（`harness_client` 的公开签名收 `Sequence[str]`，
      但调用方可以给 `Path`；合批前的管道那份一直在做这个转换，stdio 那份靠类型）。

    管道档不给 `profile` 直接抬错：端点名由它派生（`pipe_name_for(profile, root)`），没有 profile
    的那个进程连不回来，只会留下一个谁也连不上的孤儿。这个分支合批前到不了（两处
    调用方都必传），写成抬错是为了让它**继续到不了**。
    """
    if not profile and not stdio:
        raise ValueError(
            "a named-pipe serve needs a profile id: the endpoint name is derived from it")

    argv = [str(binary), SERVE_COMMAND]
    if stdio:
        argv.append(STDIO_FLAG)
    argv.extend([ROOT_FLAG, str(root)])
    if profile:
        argv.extend([PROFILE_FLAG, str(profile)])
    if workspace is not None:
        argv.extend([WORKSPACE_FLAG, str(workspace)])
    if script is not None:
        argv.extend([SCRIPT_FLAG, str(script)])
    if approval:
        argv.extend([APPROVAL_FLAG, str(approval)])
    argv.extend(str(item) for item in extra)
    return argv
