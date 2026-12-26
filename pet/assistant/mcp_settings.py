# -*- coding: utf-8 -*-
"""MCP 服务器：用户自己声明的第三方 server，以及它们的样子、启停与测试连接。

口径来自 `docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.3（生态只做接口）与 §16.1（协议子集）：

> 生态只做接口：MCP 客户端能连任何第三方 server……**没有商店、没有市场、没有我们的服务器**
> —— 所有内容都在你自己的机器上，来源与版本你自己看得见。

所以本模块只做四件事，一件都不多做：

1. **记下用户写的声明**（`mcp.json`）：serverId / 标签 / 传输（stdio 或 http）/ 启停 /
   工具过滤 / 上限。**默认一个服务器都不启用**——没配置时 `declaration()` 返回 `None`，
   交出去的声明与接线之前逐字节一致。
2. **把声明交给 Harness**：`declaration()` 产出的就是 `PET_HARNESS_HOST_TOOLS` 里 `mcp`
   那一段，Rust 侧 `pet_tools::mcp::parse_documents` 是唯一的读者。
3. **显示每一行的样子**：状态（就绪 / 出错 / 已关闭 / 未知）、版本、工具数、失败原因、
   来源与地址。状态来自一次**真连接**（`pet-harness mcp status --json`），不是猜的：
   `rows(probe=...)` 允许注入，判据因此可测；连不上时如实写"没连过"。
4. **测试连接**：`probe` 就是一次连接，页面上的「测试」按钮调的是同一个函数（`McpPage.run_probe`，
   由设置页把它放到工作线程上跑，见 `pet/assistant/offthread.py`）。五档回答
   分开说（`verdict_for` / `verdict_text`）：**通了 / 连上了但缺工具 / 鉴权失败 / 地址不通 /
   超时**——另有一个不冒充这几类的 `other`，把真实原因原样带出来（"程序起不来"不是
   "地址不通"）。

三条边界，每条都是这里最容易走歪的方向：

* **声明里只有名字，没有密钥。** header 的凭据写成 `credentialRef`（本进程环境变量的名字），
  值在 Rust 侧从环境里取、只进内存；一份带 `value` 的记录**写不进去**，落盘文件里也不会出现
  任何像密钥的值。
* **一个 server 坏了不抹掉别人。** 行是逐 server 的：坏的那行带原因，好的那行照旧就绪；
  `declaration` 不会因为一行坏掉而整段消失。
* **不替用户打开任何东西。** 新加的 server 进来是关的；关着的 server 连一次都不会被连
  （`rows()` 里它根本不进探针）。
"""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
from pathlib import Path

from . import human_error

log = logging.getLogger(__name__)

#: 存储版本，与 Rust 侧声明形状同步演进时用它说话。
STORE_VERSION = 1

#: serverId 允许的字符：`mcp:<serverId>:<tool>` 必须能无歧义地解析，所以与 Rust 侧同一张表。
SERVER_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")

#: 一次真连接的默认期限（与 Rust 侧默认 `timeoutMs` 同值）。
DEFAULT_TIMEOUT_MS = 10_000

#: 秒 → 毫秒允许的浮点误差（`0.1 * 1000` 在 IEEE 里是 100.00000000000001）。比 1 毫秒小
#: 好几个数量级，所以"细到 1 毫秒以下"的输入一定落在它外面——不拿它当四舍五入的许可。
_MS_EPSILON = 1e-6

#: 引擎接受的一次连接期限区间（毫秒，闭区间；与 Rust 侧 `MCP_MIN_TIMEOUT_MS..=MCP_MAX_TIMEOUT_MS`
#: 同一对数）。`limits.timeoutMs` 落在它外面的服务器会被引擎**整台**判为不可用——工具表里
#: 没有它的任何工具，而且不给一句话。产品侧只有这一份：设置页的输入区间、写盘前的校验、
#: 旧盘读回时的提示，三处都从这里算出来。
TIMEOUT_RANGE_MS = (100, 120_000)

TRANSPORT_KINDS = ("stdio", "http")

STATUS_TEXT = {
    "ready": "就绪",
    "error": "出错",
    "degraded": "部分可用",
    "disabled": "已关闭",
    "connecting": "正在连接",
    "unknown": "未连过",
}


def seconds_text(ms) -> str:
    """毫秒 → 秒那一串（去尾零）：100 → 「0.1」、12_500 → 「12.5」、120_000 → 「120」。"""
    return f"{float(ms) / 1000:g}"


def timeout_range_text() -> str:
    """合法区间的人话（秒），由 `TIMEOUT_RANGE_MS` 算出，不另抄一份字面量。"""
    low, high = TIMEOUT_RANGE_MS
    return f"{seconds_text(low)}–{seconds_text(high)} 秒"


def timeout_problem(ms) -> str:
    """`limits.timeoutMs` 的**唯一**判据：合法返回空串，否则是一句带区间的拒绝理由。

    形状这一半与引擎逐字对齐：Rust 侧（`mcp/config.rs::parse_limits`）用 `Value::as_u64()`
    取这个值，于是 `100.75`、`120000.0`（JSON 浮点）与**存在的** `null` 都过不去，整台
    服务器被判为不可用。Python 侧因此只认 `int`：不截断、不把 `120000.0` 当成 `120000`
    写下去（改前 `normalize_record` 用 `int()` 截了一次，盘上换了数却一句话都没有，而引擎
    读到的仍是那个浮点）。
    """
    low, high = TIMEOUT_RANGE_MS
    if isinstance(ms, bool) or not isinstance(ms, int):
        return (f"超时必须是整数毫秒（引擎只认整数，浮点、null 与字符串都过不去），现在是 "
                f"{_timeout_value_text(ms)}；合法区间是 {timeout_range_text()}"
                f"（{low}–{high} 毫秒），形状不对的这一台会被引擎整台判为不可用，"
                f"它的工具一个都不会出现")
    if not (low <= ms <= high):
        return (f"超时需在 {timeout_range_text()} 之间（{low}–{high} 毫秒），现在是 "
                f"{seconds_text(ms)} 秒；越界的值引擎会把这一台整台判为不可用，"
                f"它的工具一个都不会出现")
    return ""


def timeout_ms_from_text(text) -> tuple[int | None, str]:
    """设置页那一格（秒）→ 整数毫秒：合法 `(ms, "")`，否则 `(None, 一句人话)`。

    只在**这里**做秒 → 毫秒的换算，而且不做四舍五入：细到 1 毫秒以下的输入（`0.0999`、
    `120.0004`）当场被拒——改前先 `round()` 再判区间，于是 `0.0999` 被悄悄改成 100 毫秒
    写成合法值，用户打的那串数谁也不知道。
    """
    body = str("" if text is None else text).strip()
    if not body:
        return None, f"超时不能空着：填 {timeout_range_text()} 之间的秒数"
    try:
        seconds = float(body)
    except ValueError:
        return None, f"「{body}」不是数字：这一格填秒数（{timeout_range_text()}）"
    if not math.isfinite(seconds):
        return None, f"「{body}」不是有限的数字：这一格填 {timeout_range_text()} 之间的秒数"
    milliseconds = seconds * 1000
    if not math.isfinite(milliseconds):
        low, high = TIMEOUT_RANGE_MS
        return None, (f"「{body}」超出了超时能量的范围：合法区间是 {timeout_range_text()}"
                      f"（{low}–{high} 毫秒）")
    ms = round(milliseconds)
    if abs(milliseconds - ms) > _MS_EPSILON:
        return None, (f"「{body}」是 {milliseconds:.10g} 毫秒：超时只精确到 1 毫秒（引擎只认整数"
                      f"毫秒），这一格填 {timeout_range_text()} 之间、毫秒位是整数的秒数")
    problem = timeout_problem(ms)
    if problem:
        return None, problem
    return ms, ""


def _server_name(record: dict) -> str:
    """「标签（serverId）」：一句话点名是哪一台（没有标签时只写 serverId）。"""
    label = str((record or {}).get("label") or "")
    server_id = str((record or {}).get("serverId") or "")
    return f"{label}（{server_id}）" if label and label != server_id else (server_id or label)


def timeout_notice(record: dict, *, reset_only=False) -> str:
    """旧盘上引擎读不进去的超时：一句读得懂的话（哪一台、现在多少、为什么、怎么改）。

    只在**读到**时说话，一个字都不改用户数据——要改由用户自己来：在这一行键入区间内的值
    （会当场写进去），或者点「回到默认」。
    """
    limits = (record or {}).get("limits")
    if not isinstance(limits, dict) or "timeoutMs" not in limits:
        return ""
    ms = limits["timeoutMs"]
    problem = timeout_problem(ms)
    if not problem:
        return ""
    if reset_only:
        return (f"超时无效，原值 {_raw_json_text(ms)}。仅接受 {timeout_range_text()} 的整数毫秒值，"
                f"目前无法使用这台服务器。可恢复为 {seconds_text(DEFAULT_TIMEOUT_MS)} 秒。")
    return (f"「{_server_name(record)}」盘上的超时读不进去：{problem}。"
            f"在这一行改成区间内的值就会写进去，或者点「回到默认」写回 "
            f"{seconds_text(DEFAULT_TIMEOUT_MS)} 秒")


def _raw_json_text(value) -> str:
    """盘上那个值的原样写法：`null` 就写 null、字符串带引号——用户能在文件里看见的东西。"""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return repr(value)


def _timeout_value_text(ms) -> str:
    """那个值怎么念：整数按秒，其它按 JSON 原样（浮点带毫秒单位，别当成整数）。"""
    if isinstance(ms, bool) or not isinstance(ms, (int, float)):
        return _raw_json_text(ms)
    if isinstance(ms, int):
        return f"{seconds_text(ms)} 秒"
    return f"{_raw_json_text(ms)} 毫秒"


class McpSettings:
    """用户声明的 MCP 服务器（一份 JSON 文件，一行一个 server）。"""

    def __init__(self, store_path: Path):
        self.store_path = Path(store_path)
        self._problem = ""

    # -- 读写 -------------------------------------------------------------

    def _read(self) -> list[dict]:
        self._problem = ""
        if not self.store_path.is_file():
            return []
        try:
            document = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            self._problem = human_error.text(error, hint="现在按「一个都没有」显示")
            return []
        if not isinstance(document, dict):
            self._problem = "服务器清单的形状不对（需要一个对象）"
            return []
        servers = document.get("servers", [])
        if not isinstance(servers, list):
            self._problem = "服务器清单的形状不对（servers 不是数组）"
            return []
        return [item for item in servers if isinstance(item, dict)]

    def _write(self, servers: list[dict]) -> str:
        document = {"version": STORE_VERSION, "servers": servers}
        text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
        if "sk-" in text or "Bearer " in text:
            # 兜底：任何像密钥的值都不许落盘。写入前再核一次，不指望上层的校验。
            return "清单里出现了像密钥的值，拒绝写盘"
        temporary = self.store_path.with_suffix(".json.tmp")
        try:
            self.store_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(text, encoding="utf-8")
            temporary.replace(self.store_path)
        except OSError as error:
            return human_error.text(error, hint="检查清单目录的写入权限后重试")
        self._problem = ""
        return ""

    def problems(self) -> str:
        return self._problem

    # -- 服务器 -----------------------------------------------------------

    def servers(self) -> list[dict]:
        return self._read()

    def server(self, server_id: str) -> dict | None:
        for item in self._read():
            if item.get("serverId") == server_id:
                return item
        return None

    def upsert(self, record: dict) -> str | None:
        """新增或替换一台服务器。返回 `None` 表示写成功，否则是一句人话的原因。"""
        normalized, reason = normalize_record(record)
        if normalized is None:
            return reason
        servers = self._read()
        for index, item in enumerate(servers):
            if item.get("serverId") == normalized["serverId"]:
                servers[index] = normalized
                return self._write(servers) or None
        # 新的一台：**默认关着**，用户自己打开它。声明里写了 `enabled: true` 也照写，
        # 但页面加进来时传的是 false（见 `new_record`）。
        servers.append(normalized)
        return self._write(servers) or None

    def add_servers(self, records) -> str | None:
        """导入整批预检。已有标识只能从对应行编辑。"""
        servers = self._read()
        if self._problem:
            return self._problem
        if not records:
            return "请至少添加一台服务器"
        seen = {str(item.get("serverId")) for item in servers}
        for record in records:
            item, reason = normalize_record(record)
            if item is None:
                return reason
            sid = item["serverId"]
            if sid in seen:
                return f"标识「{sid}」重复。请换一个标识，或从已有服务器行点「编辑」。"
            seen.add(sid)
            item["enabled"] = False
            servers.append(item)
        return self._write(servers) or None

    def update_server(self, original: dict, *, label=None, target=None, reset=False) -> str | None:
        """只改用户确认的字段，保留凭据引用、过滤、启停与其它限制。"""
        servers = self._read()
        sid = original["serverId"]
        matches = [item for item in servers if item.get("serverId") == sid]
        if len(matches) != 1 or json.dumps(matches[0], sort_keys=True) != json.dumps(original, sort_keys=True):
            return f"「{sid}」的配置已变化，请重新打开这一行。"
        item = matches[0]
        if reset:
            if not timeout_notice(item):
                return "超时已可用，请刷新后再试。"
            item["limits"]["timeoutMs"] = DEFAULT_TIMEOUT_MS
        else:
            item["label"] = label or sid
            if target is not None:
                item["transport"].update(target)
        _, reason = normalize_record(item)
        return reason or self._write(servers) or None

    def remove(self, server_id: str) -> str | None:
        servers = self._read()
        remaining = [item for item in servers if item.get("serverId") != server_id]
        if len(remaining) == len(servers):
            return f"清单里没有叫 {server_id!r} 的服务器"
        return self._write(remaining) or None

    def set_enabled(self, server_id: str, enabled: bool) -> str | None:
        servers = self._read()
        for item in servers:
            if item.get("serverId") == server_id:
                item["enabled"] = bool(enabled)
                return self._write(servers) or None
        return f"清单里没有叫 {server_id!r} 的服务器"

    # -- 声明 -------------------------------------------------------------

    def declaration(self) -> dict | None:
        """交给 Harness 的 `mcp` 段；一台服务器都没有时是 `None`。"""
        servers = self._read()
        if not servers:
            return None
        return {"servers": servers}

    # -- 状态行 -----------------------------------------------------------

    def rows(self, probe=None) -> list[dict]:
        """逐 server 一行：来源、地址、启停、状态、版本、工具数、失败原因。"""
        servers = self._read()
        if not servers:
            return []
        enabled = [item for item in servers if item.get("enabled")]
        states: dict[str, dict] = {}
        #: 引擎自己点名的问题（`servers[<下标>]: <它说的话>`），按**发过去的那一份**对回 serverId
        declared_problems: dict[str, str] = {}
        probe_problem = ""
        #: 与那句人话配对的**技术原文**（只进 tooltip / 日志，不上屏）
        probe_detail = ""
        if enabled:
            caller = probe or default_probe
            try:
                payload = caller({"servers": enabled}) or {}
                for state in payload.get("servers", []) or []:
                    if isinstance(state, dict) and state.get("serverId"):
                        states[str(state["serverId"])] = state
                declared_problems = _problems_by_server(payload, enabled)
            except Exception as error:  # noqa: BLE001 - 探针失败是一行的人话，不是崩溃
                log.warning("MCP 探针失败（状态未知）", exc_info=True)
                probe_problem = human_error.text(error, hint="状态这一列先空着")
                probe_detail = human_error.detail(error)
        rows: list[dict] = []
        for item in servers:
            server_id = str(item.get("serverId", ""))
            transport = item.get("transport") or {}
            state = states.get(server_id, {})
            enabled_here = bool(item.get("enabled"))
            declared = declared_problems.get(server_id, "")
            if not enabled_here:
                status = "disabled"
                reason = TEST_DISABLED_REASON
            elif state.get("status"):
                status = str(state.get("status"))
                reason = str(state.get("reason") or "")
            else:
                status = "unknown"
                # 引擎读不了这一台的声明时，它连一行状态都不会有——只有 `problems` 里那一句。
                # 这正是"设置页说已启用、工具表里一个工具都没有、屏幕上没有一句话"的现场。
                reason = (
                    f"引擎拒绝了这一台的声明，所以它一个工具都不会出现（它说的是：{declared}）"
                    if declared
                    else probe_problem or "这一次没有它的状态：还没连上，或者它没有回答"
                )
            info = state.get("serverInfo") or {}
            rows.append(
                {
                    "serverId": server_id,
                    "label": str(item.get("label") or server_id),
                    "transport": str(transport.get("kind") or ""),
                    "target": _target_text(transport),
                    "timeoutWarning": timeout_notice(item, reset_only=True),
                    "enabled": enabled_here,
                    "status": status,
                    "reasonText": reason,
                    "reasonDetail": (
                        str(state.get("reasonDetail") or "")
                        or declared
                        or (probe_detail if status == "unknown" and not state.get("status") else "")),
                    "serverVersion": str(info.get("version") or ""),
                    "serverName": str(info.get("name") or ""),
                    "toolCount": int(state.get("toolCount") or 0),
                    "observedAt": int(state.get("observedAt") or 0),
                    "protocolVersion": str(state.get("protocolVersion") or ""),
                    "tools": list(state.get("tools") or []),
                }
            )
        return rows


def _problems_by_server(payload: dict, sent: list[dict]) -> dict[str, str]:
    """把引擎的 `problems`（`servers[<下标>]: <它说的话>`）对回 serverId。

    下标是**我们发过去那一刻**的顺序（`rows()` 递的就是启用中的那一份），所以对得回；对不上
    的（声明级问题、或者引擎换了措辞）一律不进行——猜一个归属比不显示更糟。
    """
    by_server: dict[str, str] = {}
    for problem in payload.get("problems") or []:
        head, separator, rest = str(problem).partition(": ")
        if not separator or not (head.startswith("servers[") and head.endswith("]")):
            continue
        try:
            index = int(head[len("servers["):-1])
        except ValueError:
            continue
        if 0 <= index < len(sent):
            server_id = str(sent[index].get("serverId") or "")
            if server_id:
                by_server[server_id] = rest.strip()
    return by_server


def new_record(server_id: str, label: str, transport: dict) -> dict:
    """加一台新服务器时的形状：**默认关着**，用户自己打开。"""
    return {
        "serverId": server_id,
        "label": label,
        "enabled": False,
        "transport": transport,
    }


def parse_pasted(text: str) -> tuple[list[dict], str]:
    """解析「添加服务器」里粘贴进来的一份配置；返回 `(记录列表, 原因)`。

    认三种写法，因为用户手边的东西就这三种：我们自己的 `{"servers": [...]}`、常见客户端
    的 `{"mcpServers": {名字: {...}}}`（`command`/`args` 或 `url`），以及单独一条带
    `serverId` 的记录。**不猜**：认不出来就说认不出来，不把一份半懂的配置写进清单。

    导入只登记服务器，不沿用来源的启用状态。形状校验由 `add_servers` 统一调用 `normalize_record`。
    """
    body = (text or "").strip()
    if not body:
        return [], "粘贴框是空的：把服务器配置（JSON）粘进来"
    try:
        document = json.loads(body)
    except json.JSONDecodeError as error:
        return [], f"这不是合法的 JSON（{error.msg}，第 {error.lineno} 行第 {error.colno} 列）"
    if isinstance(document, list):
        items = document
    elif isinstance(document, dict):
        if isinstance(document.get("mcpServers"), dict):
            return _from_named_specs(document["mcpServers"])
        if isinstance(document.get("servers"), list):
            items = document["servers"]
        elif document.get("serverId"):
            items = [document]
        else:
            return [], (
                '看不懂这份配置：需要 {"servers": [...]}、{"mcpServers": {...}}，'
                "或者一条带 serverId 的记录"
            )
    else:
        return [], "看不懂这份配置：最外层必须是对象或数组"
    if any(not isinstance(item, dict) for item in items):
        return [], "一台服务器必须是一个对象，请检查配置列表"
    records = [dict(item, enabled=False) for item in items]
    if not records:
        return [], "这份配置里一台能用的服务器都没有"
    return records, ""


def _from_named_specs(mapping: dict) -> tuple[list[dict], str]:
    """`{名字: {command, args}}` 这种写法 → 我们的记录形状（默认关着）。"""
    records: list[dict] = []
    for raw_name, spec in mapping.items():
        name = str(raw_name).strip()
        if not isinstance(spec, dict):
            return [], f"{name!r} 这一台不是一个对象"
        server_id = _server_id_from_name(name)
        if not server_id:
            return [], (
                f"{name!r} 变不出能用的 serverId（只能字母、数字、`-`、`_`）：给它起个英文名"
            )
        if spec.get("env") is not None or spec.get("headers") is not None:
            return [], (
                f"{name!r} 里带了 env/headers 的值：凭据只能写成 "
                '[{"name": ..., "credentialRef": "环境变量名"}]，'
                "字面量值不落盘"
            )
        record = {"serverId": server_id, "label": name, "enabled": False}
        command = spec.get("command")
        if command:
            args = spec.get("args") or []
            if not isinstance(args, list):
                return [], f"{name!r} 的 args 必须是数组"
            record["transport"] = {
                "kind": "stdio",
                "command": [str(command)] + [str(item) for item in args],
            }
        elif spec.get("url"):
            record["transport"] = {"kind": "http", "url": str(spec["url"])}
        else:
            return [], f"{name!r} 既没有 command 也没有 url：这一台没法启动"
        records.append(record)
    if not records:
        return [], "这份配置里一台能用的服务器都没有"
    return records, ""


def _server_id_from_name(name: str) -> str:
    """名字 → serverId：`mcp:<serverId>:<tool>` 要能无歧义解析，只能用那张字符表。"""
    return "".join(
        char if char in SERVER_ID_CHARS else "-" for char in str(name)
    ).strip("-")


def command_tokens(text: str) -> list[str]:
    """一行命令 → argv：按空白切，认成对的引号（引号本身不进 argv）。

    刻意不用 `shlex`：Windows 上 `posix=False` 会把引号留在 token 里（`"C:\\a b\\x.exe"`
    原样带引号交给 spawn），`posix=True` 又会吃掉路径里的反斜杠——两条都不对，而且同一行
    输入在两个平台上会拆出不同的 argv。这里只做最小的一件事：引号内不切分、引号本身丢掉；
    不做转义（引号里套引号不在 MCP 命令的常见需求里，真要那样就写 JSON 配置那条路）。
    """
    tokens: list[str] = []
    current: list[str] = []
    quote = ""
    for char in str(text or ""):
        if quote:
            if char == quote:
                quote = ""
            else:
                current.append(char)
        elif char in "\"'":
            quote = char
        elif char.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def record_from_command(
    server_id: str, label: str, command_line: str, *, cwd: str = ""
) -> tuple[dict | None, str]:
    """「填命令行」那条路：一行命令拆成 argv（协议要的是 argv，不是一整行 shell 串）。"""
    tokens = command_tokens(command_line)
    if not tokens:
        return None, "命令行是空的：写清要启动的程序和它的参数"
    transport: dict = {"kind": "stdio", "command": tokens}
    if cwd.strip():
        transport["cwd"] = cwd.strip()
    return new_record(server_id.strip(), label.strip() or server_id.strip(), transport), ""


def record_from_url(server_id: str, label: str, url: str) -> tuple[dict | None, str]:
    """「填地址」那条路：http 传输；头的凭据仍只认 credentialRef。"""
    address = (url or "").strip()
    if not address:
        return None, "地址是空的：写 http:// 或 https:// 地址"
    return new_record(
        server_id.strip(), label.strip() or server_id.strip(),
        {"kind": "http", "url": address},
    ), ""


def normalize_record(record: dict) -> tuple[dict | None, str]:
    """校验并规整一条声明。形状必须与 Rust 侧同一份（多一个键就会被那边拒掉）。"""
    if not isinstance(record, dict):
        return None, "一台服务器必须是一个对象"
    server_id = str(record.get("serverId", "")).strip()
    if not server_id:
        return None, "serverId 不能为空"
    if not set(server_id) <= SERVER_ID_CHARS:
        return None, f"serverId {server_id!r} 只能用字母、数字、`-` 和 `_`：工具名要靠它解析"
    normalized: dict = {"serverId": server_id}
    normalized["label"] = str(record.get("label") or server_id)
    normalized["enabled"] = bool(record.get("enabled", False))
    transport = record.get("transport")
    if not isinstance(transport, dict):
        return None, "transport 必须是对象（kind: stdio 或 http）"
    kind = str(transport.get("kind", "")).strip()
    if kind not in TRANSPORT_KINDS:
        return None, f"transport.kind {kind!r} 不是这一版能说的（stdio / http）"
    if kind == "stdio":
        command = transport.get("command")
        if not isinstance(command, list) or not command:
            return None, "stdio 传输需要 `command` 这串 argv（不是一整行 shell 字符串）"
        argv = [str(item) for item in command if str(item).strip()]
        if len(argv) != len(command):
            return None, "command 里每一项都必须是非空字符串"
        spec: dict = {"kind": "stdio", "command": argv}
        if transport.get("cwd"):
            spec["cwd"] = str(transport["cwd"])
        env, reason = _credentials(transport.get("env"), "env")
        if env is None:
            return None, reason
        if env:
            spec["env"] = env
    else:
        url = str(transport.get("url", "")).strip()
        lowered = url.lower()
        if not (lowered.startswith("http://") or lowered.startswith("https://")):
            return None, f"transport.url {url!r} 必须是 http:// 或 https:// 地址"
        spec = {"kind": "http", "url": url}
        headers, reason = _credentials(transport.get("headers"), "headers")
        if headers is None:
            return None, reason
        if headers:
            spec["headers"] = headers
    normalized["transport"] = spec
    filter_value = record.get("toolFilter")
    if isinstance(filter_value, dict):
        tool_filter = {}
        for key in ("allow", "deny"):
            values = filter_value.get(key)
            if isinstance(values, list):
                tool_filter[key] = [str(item) for item in values]
        if tool_filter:
            normalized["toolFilter"] = tool_filter
    limits = record.get("limits")
    if isinstance(limits, dict):
        clean = {}
        # 越界/形状不对的期限不许"透传"给引擎，也不许静默丢掉或截断：一份写不进去的记录要
        # 当场说是哪一台、现在是什么值（引擎那边会把整台服务器判掉，屏幕上却没有一句话）。
        # **键在就判**：`null` 与"没写这个键"在引擎两侧是两个意思（`as_u64()` 对 null 直接
        # 失败，缺键才是"用默认"），所以 `null` 不再被当成没填悄悄抹掉。
        if "timeoutMs" in limits:
            timeout = limits["timeoutMs"]
            problem = timeout_problem(timeout)
            if problem:
                return None, f"「{_server_name(record)}」的{problem}"
            clean["timeoutMs"] = timeout
        if isinstance(limits.get("maxOutputBytes"), (int, float)):
            clean["maxOutputBytes"] = int(limits["maxOutputBytes"])
        if isinstance(limits.get("maxTools"), (int, float)):
            clean["maxTools"] = int(limits["maxTools"])
        if clean:
            normalized["limits"] = clean
    return normalized, ""


def _credentials(value, field: str) -> tuple[list[dict] | None, str]:
    if value is None:
        return [], ""
    if not isinstance(value, list):
        return None, f"{field} 必须是 {{name, credentialRef}} 的数组"
    entries: list[dict] = []
    for item in value:
        if not isinstance(item, dict):
            return None, f"{field} 的每一项都必须是对象"
        for key in item:
            if key not in ("name", "credentialRef"):
                # 一个字面量密钥会被写进一份可能被复制/上传的文件里；唯一接受的形状是引用。
                return (
                    None,
                    f"{field} 里出现了 {key!r}：凭据只能是 name 加 credentialRef"
                    "（值放在环境变量里，不落盘）",
                )
        name = str(item.get("name", "")).strip()
        reference = str(item.get("credentialRef", "")).strip()
        if not name or not reference:
            return None, f"{field} 的每一项都要有 name 和 credentialRef"
        entries.append({"name": name, "credentialRef": reference})
    return entries, ""


def _target_text(transport: dict) -> str:
    if transport.get("kind") == "http":
        return _redact_url(str(transport.get("url", "")))
    command = transport.get("command") or []
    return str(command[0]) if command else ""


def _redact_url(url: str) -> str:
    """页面能显示的地址：去掉 user-info 与查询串（那两个地方常常带 token）。"""
    text = url
    if "://" in text:
        scheme, rest = text.split("://", 1)
        for separator in ("/", "?", "#"):
            if separator in rest:
                authority, tail = rest.split(separator, 1)
                rest = authority + separator + tail
                break
        if "@" in rest.split("/")[0]:
            rest = rest.split("@", 1)[1]
        text = scheme + "://" + rest
    for separator in ("?", "#"):
        if separator in text:
            text = text.split(separator, 1)[0]
    return text


def status_text(status: str) -> str:
    return STATUS_TEXT.get(status, status)


def engine_binary() -> Path:
    """执行引擎可执行文件的**唯一**解析入口：就是 `locate_pet_harness()`，没有第二份判断。

    这里曾经另写一份（`os.environ["PET_HARNESS_BIN"] or shutil.which("pet-harness")`），
    后果是正常启动——没设环境变量、PATH 里也没有——的时候「测试连接」在握手之前就报
    「找不到执行引擎」，而定位器明明拿得到开发树/随包的那一份：两份真相里较少的那一份说了算。
    """
    from ..harness_client import locate

    try:
        return locate.locate_pet_harness()
    except locate.HarnessBinaryMissing as error:
        raise RuntimeError(_engine_missing_text(error)) from error


def _engine_missing_text(error) -> str:
    """解析失败的那一句：搜索面取自定位器自己的说明（`description()`），不另列一份候选。

    只在**真的**解析不到时出现，并且不拿「环境变量没设」冒充原因——没设 `PET_HARNESS_BIN`
    是正常安装的常态，它从来不是判据。
    """
    from ..harness_client import locate

    plan = locate.description()
    override_key = str(plan["environmentOverride"])
    override = str(os.environ.get(override_key) or "").strip()
    if override:
        # 覆盖值是隔离边界（设了就不再往下找），所以那一次搜索面就是它自己。
        surfaces = f"{override_key}={override}（覆盖值优先，不回落）"
    else:
        surfaces = (
            f"包内 {len(plan['packaged'])} 处、"
            f"开发位 {len(plan['dev'])} 处、"
            f"PATH 上的 {plan['pathLookup']}"
        )
    return f"找不到执行引擎：已尝试 {surfaces}（{error}）"


def default_probe(declaration: dict) -> dict:
    """真连接一次：跑 `pet-harness mcp status --json`（同一个二进制、同一份声明）。

    `declaration` 是 **`mcp` 那一段**（`{"servers": [...]}`），与 `McpSettings.declaration()`
    同一个形状。环境变量要的是**整份主机能力声明**，所以这里套一层 `mcp`——Rust 侧
    `pet_tools::HostTools::parse` 是唯一读者，它按 `{"mcp": {"servers": [...]}}` 取值。
    少这一层，命令会成功返回一个"零台 server"的报告，页面于是显示"没连上"——那是一个
    真实发生过的缺陷，`test_the_default_probe_really_runs_the_binary` 就是它的判据。

    引擎由 `engine_binary()` 解析（即 `locate_pet_harness()`）：这一层只负责连接与解包。
    """
    binary = engine_binary()
    environment = dict(os.environ)
    environment["PET_HARNESS_HOST_TOOLS"] = json.dumps(
        {"mcp": declaration}, ensure_ascii=False
    )
    completed = subprocess.run(  # noqa: S603 - 固定的 argv，没有 shell
        [binary, "mcp", "status", "--json"],
        capture_output=True,
        timeout=120,
        env=environment,
        check=False,
    )
    text = completed.stdout.decode("utf-8", "replace").strip()
    if not text:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(detail or f"执行引擎退出码 {completed.returncode}，没有输出")
    return json.loads(text)


# ---------------------------------------------------------------------------
# 「测试连接」的四种回答
# ---------------------------------------------------------------------------

TEST_CONNECTED = "connected"
#: 握手成了，但**有工具不可用**（引擎 `degraded`）。它不是"通了"的另一种说法：
#: 用户要找的那个工具，多半就是缺的那个，所以这一档必须自己占一句话、且先说缺什么。
TEST_DEGRADED = "degraded"
TEST_AUTH_FAILED = "auth_failed"
TEST_UNREACHABLE = "unreachable"
TEST_TIMEOUT = "timeout"
#: 不属于上面四类的真实原因。**不许**把它并进任何一类：把"程序起不来"说成"地址不通"、
#: 或者把"证书不对"说成"超时"，用户会按错的方向去修。
TEST_OTHER = "other"
TEST_DISABLED = "disabled"
TEST_DISABLED_REASON = "这台服务器已停用，启用后才能测试。"

_AUTH_MARKERS = ("401", "403", "unauthor", "forbidden", "authenticat", "鉴权", "凭据", "token")
_TIMEOUT_MARKERS = ("timed out", "timeout", "超时", "deadline")
_UNREACHABLE_MARKERS = (
    "refused", "unreachable", "no route", "getaddrinfo", "name or service",
    "nodename", "econnrefused", "enotfound", "connection reset", "broken pipe",
)

VERDICT_TEXT = {
    TEST_CONNECTED: "通了：它答上了这一轮握手，工具清单也拿到了",
    #: `degraded` 的句子由 `verdict_text` 现算（要带上**缺几项**），这里留一句兜底：
    #: 只有"缺几项"这个事实也读不出来时才会用到它。
    TEST_DEGRADED: "连上了，但部分工具不可用",
    TEST_AUTH_FAILED: "鉴权失败：地址是通的，是它拒了这份凭据",
    TEST_UNREACHABLE: "地址不通：没能连到那台服务器",
    TEST_TIMEOUT: "超时：期限内它没有说话",
}
#: `degraded` 那一档的首句模板。**首句**就要说清"连上了、但缺 N 个"：先报"通了"再补充，
#: 读的人只会记住前四个字（审计榜第 6 条的原话）。
DEGRADED_HEAD = "连上了，但有 {count} 个工具不可用"
DEGRADED_HEAD_UNCOUNTED = "连上了，但有工具不可用"


def state_problems(state: dict) -> list[str]:
    """一次探测结果里，引擎**逐条**说出来的工具问题（`degraded` 的"缺几项"从它数）。"""
    return [str(problem) for problem in (state.get("problems") or []) if str(problem).strip()]


def _has_marker(text: str, markers) -> bool:
    lowered = str(text).lower()
    return any(marker in lowered for marker in markers)


def verdict_for(*, status: str = "", reason: str = "", error: str = "") -> str:
    """把一次连接的事实归到各档回答之一（或那个不冒充它们的 `other`）。"""
    if status == "degraded":
        return TEST_DEGRADED
    if status == "ready":
        return TEST_CONNECTED
    text = f"{reason} {error}"
    if _has_marker(text, _TIMEOUT_MARKERS):
        return TEST_TIMEOUT
    if _has_marker(text, _AUTH_MARKERS):
        return TEST_AUTH_FAILED
    if _has_marker(text, _UNREACHABLE_MARKERS):
        return TEST_UNREACHABLE
    return TEST_OTHER


def verdict_text(verdict: str, reason: str = "", *, missing: int | None = None) -> str:
    """一句人话 + 它自己说的那句原因（原因不吞，修的时候要用）。

    `missing` 只对 `TEST_DEGRADED` 有意义：它是引擎逐条点名的**不可用工具数**。数不出来时
    传 `None`，句子退回"有工具不可用"——不编一个数字。
    """
    if verdict == TEST_DEGRADED:
        base = (DEGRADED_HEAD.format(count=int(missing)) if missing
                else DEGRADED_HEAD_UNCOUNTED)
    else:
        base = VERDICT_TEXT.get(verdict)
    if base is None:
        return f"没连上：{reason or '它没有给出原因'}"
    if reason:
        return f"{base}（它说的是：{reason}）"
    return base


def verdict_text_for_state(state: dict) -> str:
    """一次探测结果里**某一台**的那句话（「测试连接」与状态行共用这一份措辞）。

    为什么要有它：异步之后，界面上那句话不再由一次同步调用返回，而是从结果里现算。
    两处各写一套就会漂移——漂移的那一侧正是审计看到"先说通了"的那一侧。
    """
    status = str(state.get("status") or "")
    reason = str(state.get("reason") or "")
    problems = state_problems(state)
    return verdict_text(verdict_for(status=status, reason=reason), reason,
                        missing=len(problems) if problems else None)


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


class McpPage:
    """MCP 页：一行一台 server，来源 / 地址 / 版本 / 启停 / 失败原因都在这一行。

    与 `SkillsPage` 同一个结构：判据在 `McpSettings` 里，页面只搬字段，因此不需要窗口系统
    就能测（`tests/test_assistant_mcp_settings.py`）。

    **一次操作只连一遍**（2026-12-05，审计榜第 1 条）：连接是阻塞的（慢服务器实测 3–4 秒），
    所以"谁去连、连完记在哪儿"是这一层的事。`run_probe()` 是唯一真连一次的地方；`observe()`
    把那次的结果记下来，`visible_rows(probe=False)` / `describe(probe=False)` 只**重放**它，
    不再连第二次——原来的 `refresh()` 会连一遍、每一行 `describe()` 再连一遍，一次点击
    实测打了 3 次握手。GUI 侧（`agent_pages.McpWidget`）把 `run_probe()` 放在工作线程上跑。
    """

    def __init__(self, settings: McpSettings, probe=None, parent=None):
        self.settings = settings
        self.probe = probe
        self.parent = parent
        self.widget = None
        #: 最近一次**已经完成**的探测：`(声明键, 结果或 None, 错误文本)`。
        self._observed: tuple[str, dict | None, str] | None = None
        #: 探测代次：每次发起 / 作废都往前一格；结算时对不上代次的旧结果不记账。
        self._probe_generation = 0

    # -- 探测（一次操作只连一遍）------------------------------------------
    def declaration_to_probe(self) -> dict | None:
        """这一次要连的那一份声明（形状与 `McpSettings.rows()` 递给探针的一致）。

        没有启用中的服务器时返回 `None`：没有要连的东西，就不该起一次连接。
        """
        enabled = [item for item in self.settings.servers() if item.get("enabled")]
        return {"servers": enabled} if enabled else None

    @staticmethod
    def declaration_key(declaration) -> str:
        """声明的稳定键：同一份声明（同样顺序）→ 同一个键。"""
        if not declaration:
            return ""
        return json.dumps(declaration, sort_keys=True, ensure_ascii=False)

    def begin_probe(self) -> dict | None:
        """发起一次探测：捕获此刻的声明、它的稳定键与当代代次。

        没有启用中的服务器时返回 `None`（与 `declaration_to_probe` 同一口径）。
        返回的请求原样交给 worker，结果回到 `observe` 时按这份声明键与代次归属。
        """
        declaration = self.declaration_to_probe()
        if declaration is None:
            return None
        self._probe_generation += 1
        return {
            "declaration": declaration,
            "declarationKey": self.declaration_key(declaration),
            "generation": self._probe_generation,
        }

    def invalidate_probe(self) -> None:
        """作废已经发起、尚未结算的探测：取消或声明改动后，迟到结果不再记账。"""
        self._probe_generation += 1

    def run_probe(self, request: dict) -> dict:
        """真连一次（阻塞）。**只能在 worker 线程上调用**（GUI 侧见 `offthread`）。

        `request` 是 `begin_probe()` 的那一份；结果把发起时的声明键与代次一并带回，
        结算方据此判断它还能不能记在当前的声明上。兼容直接传一份原始声明：
        那种调用原样返回探针载荷。
        """
        if isinstance(request, dict) and "declaration" in request:
            declaration = request.get("declaration") or {}
            payload = (self.probe or default_probe)(declaration) or {}
            return {
                "declarationKey": str(request.get("declarationKey") or ""),
                "generation": int(request.get("generation") or 0),
                "payload": payload,
            }
        return (self.probe or default_probe)(request) or {}

    def observe(self, payload=None, error: str = "", *, declaration_key=None,
                generation=None) -> bool:
        """记下一次探测的结局；只有发起时的那份声明仍然是此刻的声明时才记账。

        `declaration_key` / `generation` 来自发起探测的那一份请求（worker 结果带回）。
        外部改了 `mcp.json`、编辑了声明、或者这一次已经被取消 / 作废时，结果不再对应
        此刻的声明，返回 `False` 且不覆盖已有记录——不拿旧声明那份状态冒充新声明。
        """
        current_key = self.declaration_key(self.declaration_to_probe())
        if declaration_key is not None and str(declaration_key) != current_key:
            return False
        if generation is not None and int(generation) != self._probe_generation:
            return False
        self._observed = (current_key, payload, str(error or ""))
        return True

    def forget_observation(self) -> None:
        self._observed = None
        self.invalidate_probe()

    def _replay(self, declaration) -> dict:
        """`rows()` 的探针位：只重放已经拿到的结果，**一次都不连**。"""
        if self._observed is None or self._observed[0] != self.declaration_key(declaration):
            return {}
        _key, payload, error = self._observed
        if error:
            raise RuntimeError(error)      # 与真探针抛出时同一句话：行照实说原因
        return payload or {}

    def rows_without_probing(self) -> list[dict]:
        """按**已观测到**的结果画行（没有观测就是"未连过"）。"""
        return self.settings.rows(probe=self._replay)

    def visible_rows(self, *, probe: bool = True) -> list[dict]:
        return self.settings.rows(probe=self.probe) if probe else self.rows_without_probing()

    def describe(self, server_id: str, *, probe: bool = True) -> str:
        for row in self.visible_rows(probe=probe):
            if row["serverId"] != server_id:
                continue
            parts = [f"{row['label']}（{row['serverId']}）", f"{row['transport']} · {row['target']}"]
            parts.append(f"状态：{status_text(row['status'])}")
            if row["serverVersion"]:
                parts.append(f"版本：{row['serverVersion']}")
            if row["toolCount"]:
                parts.append(f"工具：{row['toolCount']} 个")
            parts.append("已启用" if row["enabled"] else "未启用")
            if row["reasonText"]:
                parts.append(f"原因：{row['reasonText']}")
            return " · ".join(parts)
        return f"没有叫 {server_id!r} 的服务器"

    def toggle(self, server_id: str, enabled: bool) -> str | None:
        return self.settings.set_enabled(server_id, enabled)

    def test_connection(self, server_id: str) -> dict:
        """测试已启用的服务器；停用时返回 `disabled`，不发探针。

        `verdict` 与 `text` 给设置页展示，`ok` 只表示握手成功。**这是同步的那一条**
        （纯逻辑测试与探针脚本用）；设置页上的按钮走 `agent_pages.McpWidget.test_connection`，
        那里把同一次连接放到工作线程上。
        """
        record = self.settings.server(server_id)
        if record is None:
            reason = f"没有叫 {server_id!r} 的服务器"
            return {
                "ok": False, "reason": reason,
                "verdict": TEST_OTHER, "text": verdict_text(TEST_OTHER, reason),
            }
        if not record.get("enabled"):
            return {
                "ok": False, "reason": TEST_DISABLED_REASON,
                "verdict": TEST_DISABLED, "text": f"没有发起连接：{TEST_DISABLED_REASON}",
            }
        caller = self.probe or default_probe
        try:
            payload = caller({"servers": [record]}) or {}
        except Exception as error:  # noqa: BLE001 - 失败要说出来，不是抛给界面线程
            detail = f"{type(error).__name__}: {error}"
            verdict = verdict_for(error=detail)
            return {
                "ok": False,
                "reason": human_error.text(error, hint="检查地址与网络后再试"),
                "verdict": verdict,
                "text": verdict_text(verdict, detail),
            }
        for state in payload.get("servers", []) or []:
            if state.get("serverId") == server_id:
                verdict = verdict_for(
                    status=str(state.get("status") or ""), reason=str(state.get("reason") or "")
                )
                return {
                    "ok": verdict == TEST_CONNECTED,
                    "reason": str(state.get("reason") or ""),
                    "state": state,
                    "verdict": verdict,
                    "text": verdict_text_for_state(state),
                }
        reason = "没有拿到它的状态"
        return {
            "ok": False, "reason": reason,
            "verdict": TEST_OTHER, "text": verdict_text(TEST_OTHER, reason),
        }
