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
4. **测试连接**：`probe` 就是一次连接，页面上的「测试」按钮调的是同一个函数。四种回答
   分开说（`verdict_for` / `verdict_text`）：**通了 / 鉴权失败 / 地址不通 / 超时**——另有
   一个不冒充这四类的 `other`，把真实原因原样带出来（"程序起不来"不是"地址不通"）。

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
import os
import shutil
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

TRANSPORT_KINDS = ("stdio", "http")

STATUS_TEXT = {
    "ready": "就绪",
    "error": "出错",
    "degraded": "部分可用",
    "disabled": "已关闭",
    "connecting": "正在连接",
    "unknown": "未连过",
}


class McpSettings:
    """用户声明的 MCP 服务器（一份 JSON 文件，一行一个 server）。"""

    def __init__(self, store_path: Path):
        self.store_path = Path(store_path)
        self._problem = ""

    # -- 读写 -------------------------------------------------------------

    def _read(self) -> list[dict]:
        if not self.store_path.is_file():
            return []
        try:
            document = json.loads(self.store_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            self._problem = human_error.text(error, hint="现在按「一个都没有」显示")
            return []
        servers = document.get("servers", [])
        if not isinstance(servers, list):
            self._problem = "服务器清单的形状不对（servers 不是数组）"
            return []
        return [item for item in servers if isinstance(item, dict)]

    def _write(self, servers: list[dict]) -> str:
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        document = {"version": STORE_VERSION, "servers": servers}
        text = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
        if "sk-" in text or "Bearer " in text:
            # 兜底：任何像密钥的值都不许落盘。写入前再核一次，不指望上层的校验。
            return "清单里出现了像密钥的值，拒绝写盘"
        temporary = self.store_path.with_suffix(".json.tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(self.store_path)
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
            if not enabled_here:
                status = "disabled"
                reason = "已关闭：开着它才会去连"
            elif state.get("status"):
                status = str(state.get("status"))
                reason = str(state.get("reason") or "")
            else:
                status = "unknown"
                reason = probe_problem or "这一次没有它的状态：还没连上，或者它没有回答"
            info = state.get("serverInfo") or {}
            rows.append(
                {
                    "serverId": server_id,
                    "label": str(item.get("label") or server_id),
                    "transport": str(transport.get("kind") or ""),
                    "target": _target_text(transport),
                    "enabled": enabled_here,
                    "status": status,
                    "reasonText": reason,
                    "reasonDetail": (
                        str(state.get("reasonDetail") or "")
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

    形状校验不在这里：产出的记录交给 `upsert` → `normalize_record`，一份输入只有一处判据。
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
    records = [item for item in items if isinstance(item, dict)]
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
        if isinstance(limits.get("timeoutMs"), (int, float)):
            clean["timeoutMs"] = int(limits["timeoutMs"])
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


def default_probe(declaration: dict) -> dict:
    """真连接一次：跑 `pet-harness mcp status --json`（同一个二进制、同一份声明）。

    `declaration` 是 **`mcp` 那一段**（`{"servers": [...]}`），与 `McpSettings.declaration()`
    同一个形状。环境变量要的是**整份主机能力声明**，所以这里套一层 `mcp`——Rust 侧
    `pet_tools::HostTools::parse` 是唯一读者，它按 `{"mcp": {"servers": [...]}}` 取值。
    少这一层，命令会成功返回一个"零台 server"的报告，页面于是显示"没连上"——那是一个
    真实发生过的缺陷，`test_the_default_probe_really_runs_the_binary` 就是它的判据。
    """
    binary = os.environ.get("PET_HARNESS_BIN") or shutil.which("pet-harness")
    if not binary:
        raise RuntimeError("找不到执行引擎")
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
TEST_AUTH_FAILED = "auth_failed"
TEST_UNREACHABLE = "unreachable"
TEST_TIMEOUT = "timeout"
#: 不属于上面四类的真实原因。**不许**把它并进任何一类：把"程序起不来"说成"地址不通"、
#: 或者把"证书不对"说成"超时"，用户会按错的方向去修。
TEST_OTHER = "other"

_AUTH_MARKERS = ("401", "403", "unauthor", "forbidden", "authenticat", "鉴权", "凭据", "token")
_TIMEOUT_MARKERS = ("timed out", "timeout", "超时", "deadline")
_UNREACHABLE_MARKERS = (
    "refused", "unreachable", "no route", "getaddrinfo", "name or service",
    "nodename", "econnrefused", "enotfound", "connection reset", "broken pipe",
)

VERDICT_TEXT = {
    TEST_CONNECTED: "通了：它答上了这一轮握手，工具清单也拿到了",
    TEST_AUTH_FAILED: "鉴权失败：地址是通的，是它拒了这份凭据",
    TEST_UNREACHABLE: "地址不通：没能连到那台服务器",
    TEST_TIMEOUT: "超时：期限内它没有说话",
}


def _has_marker(text: str, markers) -> bool:
    lowered = str(text).lower()
    return any(marker in lowered for marker in markers)


def verdict_for(*, status: str = "", reason: str = "", error: str = "") -> str:
    """把一次连接的事实归到四种回答之一（或那个不冒充它们的 `other`）。"""
    if status in ("ready", "degraded"):
        return TEST_CONNECTED
    text = f"{reason} {error}"
    if _has_marker(text, _TIMEOUT_MARKERS):
        return TEST_TIMEOUT
    if _has_marker(text, _AUTH_MARKERS):
        return TEST_AUTH_FAILED
    if _has_marker(text, _UNREACHABLE_MARKERS):
        return TEST_UNREACHABLE
    return TEST_OTHER


def verdict_text(verdict: str, reason: str = "") -> str:
    """一句人话 + 它自己说的那句原因（原因不吞，修的时候要用）。"""
    base = VERDICT_TEXT.get(verdict)
    if base is None:
        return f"没连上：{reason or '它没有给出原因'}"
    if reason:
        return f"{base}（它说的是：{reason}）"
    return base


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


class McpPage:
    """MCP 页：一行一台 server，来源 / 地址 / 版本 / 启停 / 失败原因都在这一行。

    与 `SkillsPage` 同一个结构：判据在 `McpSettings` 里，页面只搬字段，因此不需要窗口系统
    就能测（`tests/test_assistant_mcp_settings.py`）。
    """

    def __init__(self, settings: McpSettings, probe=None, parent=None):
        self.settings = settings
        self.probe = probe
        self.parent = parent
        self.widget = None

    def visible_rows(self) -> list[dict]:
        return self.settings.rows(probe=self.probe)

    def describe(self, server_id: str) -> str:
        for row in self.visible_rows():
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
        """页面上那颗「测试」按钮：连一次，把这一行最新的事实带回来。

        返回值在既有的 `ok` / `reason` / `state` 之外多两栏：`verdict`（四类之一，或
        `other`）与 `text`（写在这一行上的那句话）。`ok` 仍只表示"通了"。
        """
        record = self.settings.server(server_id)
        if record is None:
            reason = f"没有叫 {server_id!r} 的服务器"
            return {
                "ok": False, "reason": reason,
                "verdict": TEST_OTHER, "text": verdict_text(TEST_OTHER, reason),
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
                reason = str(state.get("reason") or "")
                verdict = verdict_for(
                    status=str(state.get("status") or ""), reason=reason
                )
                return {
                    "ok": verdict == TEST_CONNECTED,
                    "reason": reason,
                    "state": state,
                    "verdict": verdict,
                    "text": verdict_text(verdict, reason),
                }
        reason = "没有拿到它的状态"
        return {
            "ok": False, "reason": reason,
            "verdict": TEST_OTHER, "text": verdict_text(TEST_OTHER, reason),
        }
