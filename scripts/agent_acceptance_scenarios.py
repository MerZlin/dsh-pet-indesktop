# -*- coding: utf-8 -*-
"""A 层验收场景定义（离线确定性门禁）。

**每个场景都是一件真实的用户任务**，跑的是产品自己的链路：

* 找文件/读资料、编辑文件：脚本化模型 → 真 `providers._tool_rounds` → 真工具注册表 →
  真 `pet/chat/agent_tools.py` 的 fs 工具 → 真磁盘 → 真审计；
* 查资料：同上，但外部 HTTP 在**出网缝**被替换（`pet/chat/network_policy.py` 的
  `RESOLVER` 解析缝与 `_open`/`dial` 拨号缝，外加 socket 层兜底），未登记的外部主机
  一律拒绝，因此不会产生任何外网流量；
* 定时任务：真 `SchedulerService` + 真 `SchedulerStore` + 真时间算术；只有呈现面
  （气泡/通知/暂存队列）与确认面是替身；
* 受控执行：真 `ExecRuntime` + 真 `ExecCoordinator` + 真 Win32 Job 启动器 + 真脚本进程；
  只有确认框用 `ManualConfirmBroker` 代点。

隔离纪律：每个场景都在自己的临时根里（临时 HOME/USERPROFILE/APPDATA/LOCALAPPDATA +
临时白名单目录 + 临时工作区 + 临时配置目录），真实用户目录既不进白名单也不被读取。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Sequence

from pet.config import Config

try:  # 包模式（tests 里 `from scripts.agent_acceptance import ...`）
    from .agent_acceptance import (
        KIND_DELIVER,
        KIND_REFUSE,
        Check,
        Observation,
        Scenario,
        ScenarioContext,
    )
except ImportError:  # 脚本模式（`python scripts/agent_acceptance.py`）
    from agent_acceptance import (  # type: ignore[no-redef]
        KIND_DELIVER,
        KIND_REFUSE,
        Check,
        Observation,
        Scenario,
        ScenarioContext,
    )

UTC = timezone.utc
#: 所有调度场景共用的注入墙钟（到期判定一律注入 now，禁止赌墙钟）。
BASE = datetime(2026, 10, 23, 12, 0, 0, tzinfo=UTC)
#: 调度场景用的**真实角色 id**（不是数字 slot）：记忆文件落在
#: `<sessions>/<character_id>/memory.json`，与聊天侧读取的那条路径逐字相同。
#: 数字自证曾经让"定时记忆写错角色"这条缺陷自洽地通过。
SCHED_CHARACTER = "shenshen"
#: 所有场景共用的回合标识。执行协调器按 `(origin, turn_uid)` 判定一条请求属于哪一回合，
#: 场景外部 `bind_turn` 必须与 `run_loop` 里的那个值**逐字相同**：不一致会被执行器
#: 判成 `denied/turn_superseded`（实测一次真端点执行场景就这么被误判成"跑不了脚本"）。
ACCEPT_TURN_UID = "turn-acceptance"


# ---------------------------------------------------------------------------
# 临时沙箱
# ---------------------------------------------------------------------------


class Sandbox:
    """一个场景的临时世界：临时 HOME + 临时白名单目录 + 临时工作区 + 临时配置目录。

    进入时把 `HOME` / `USERPROFILE` / `APPDATA` / `LOCALAPPDATA` 指向临时根（退出恢复），
    于是 `Path.home()`、`default_fs_roots()` 这些"按家目录推导"的默认值全部落在临时根里，
    真实用户目录既不会被登记成白名单根，也不会被读到。

    **`isolate_env=False` 只给受控执行场景用**：本机 Python 装在
    `%LOCALAPPDATA%\\Programs\\Python\\...`，把 `LOCALAPPDATA` 指到临时根会让
    `ExeRegistry` 解析不到解释器、`py_run_file` 直接变成 `denied/recipe_not_found`
    （2026-10-24 实测），验收就会把「环境解析」误判成「产品不行」。子进程的环境本来就
    由执行器自己的 allowlist 构造（不继承本进程），cwd 又是临时工作区，所以执行场景
    不需要这层父进程隔离。
    """

    _ENV_KEYS = ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA")

    def __init__(self, sid: str, *, isolate_env: bool = True) -> None:
        self.sid = sid
        self.isolate_env = bool(isolate_env)
        self.root = Path(tempfile.mkdtemp(prefix=f"feiyu-accept-{sid}-"))
        self.home = self.root / "home"
        self.desktop = self.root / "Desktop"
        self.documents = self.root / "Documents"
        self.downloads = self.root / "Downloads"
        self.workspace = self.root / "workspace"
        self.config_dir = self.root / "config"
        self.outside = self.root / "outside"
        self._saved: dict[str, str | None] = {}

    def __enter__(self) -> "Sandbox":
        for directory in (self.home, self.desktop, self.documents, self.downloads,
                          self.workspace, self.config_dir, self.outside):
            directory.mkdir(parents=True, exist_ok=True)
        if self.isolate_env:
            for key in self._ENV_KEYS:
                self._saved[key] = os.environ.get(key)
                os.environ[key] = str(self.home)
        self._clear_default_roots()
        return self

    def __exit__(self, *exc_info) -> None:
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self._saved.clear()
        self._clear_default_roots()

    @staticmethod
    def _clear_default_roots() -> None:
        """`default_fs_roots()` 是按进程缓存的：HOME 变了必须让它重算。"""
        try:
            from pet.chat import agent_tools

            agent_tools.default_fs_roots.cache_clear()
        except Exception:  # noqa: BLE001 - 缓存清理失败不影响断言（场景都显式给 roots）
            pass

    # ---- 常用**
    @property
    def audit_path(self) -> Path:
        from pet.chat.agent_tools import AUDIT_FILE_NAME

        return self.config_dir / AUDIT_FILE_NAME

    @property
    def fs_roots(self) -> tuple:
        return (self.desktop, self.documents, self.downloads)


# ---------------------------------------------------------------------------
# 脚本化端点（回环 localhost，不是外网）
# ---------------------------------------------------------------------------


def _tool_call(call_id: str, name: str, arguments: dict) -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def _no_tools() -> tuple:
    return ("json", {"role": "assistant", "content": "无需工具"})


def _answer(text: str) -> tuple:
    return ("sse", [{"delta": {"content": text}, "finish_reason": "stop"}])


@dataclass
class ScriptedEndpoint:
    """OpenAI 兼容端点的脚本替身。只监听 127.0.0.1（回环），请求体全部留证。"""

    script: list
    requests: list = None

    def __post_init__(self) -> None:
        import http.server

        self.script = list(self.script)
        self.requests = []
        self._index = 0
        self._server = None
        self._thread = None
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server 的固定名字
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                try:
                    endpoint.requests.append(json.loads(raw.decode("utf-8")))
                except Exception:  # noqa: BLE001
                    endpoint.requests.append({"_raw": "不可解析"})
                entry = endpoint._next()
                kind = entry[0]
                if kind == "json":
                    status, body, ctype = 200, json.dumps(
                        {"choices": [{"message": entry[1]}]}, ensure_ascii=False
                    ).encode("utf-8"), "application/json"
                elif kind == "sse":
                    body = b"".join(
                        b"data: " + json.dumps({"choices": [chunk]}, ensure_ascii=False).encode("utf-8") + b"\n\n"
                        for chunk in entry[1]
                    ) + b"data: [DONE]\n\n"
                    status, ctype = 200, "text/event-stream"
                else:  # ("http", code, message)
                    status = int(entry[1])
                    body = json.dumps({"error": {"message": str(entry[2])}}, ensure_ascii=False).encode("utf-8")
                    ctype = "application/json"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:  # 静音
                pass

        self._handler = Handler

    def _next(self) -> tuple:
        if self._index < len(self.script):
            entry = self.script[self._index]
            self._index += 1
            return entry
        # 脚本用完：如实报错（这通常说明场景脚本与产品的真实轮数不一致），
        # 而不是静默返回一个「无需工具」把问题藏起来。
        return ("http", 599, f"acceptance script exhausted after {self._index} requests")

    def __enter__(self) -> "ScriptedEndpoint":
        import http.server

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="accept-endpoint", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:  # noqa: BLE001
            pass

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"


class TransportMock:
    """外网替换点：产品里只有两处可拦截的出网缝，这里正好替换这两处。

    1. `network_policy.RESOLVER`（**解析缝**）→ 只记主机名、直接给一个公网地址，
       本进程不再向系统解析器问任何外部域名；
    2. `network_policy._open`（**拨号缝**）→ 登记过前缀的 URL 回放本地页面，
       其它一律记进 `blocked` 并抛 `URLError`（方向仍是「默认拒绝」）。

    另加一层 socket 兜底：`socket.getaddrinfo` / `socket.create_connection` 只放行
    回环（本地假端点在 127.0.0.1 上），任何真实的向外解析/连接都记进 `egress` 并
    拒绝——即使将来有人又绕过上面两条缝，对应的断言也会红，而不是像 2026-10-31
    那样"外网真的走了、断言还是绿的"。

    为什么不再替换 `urllib.request.urlopen`（2026-10-31 事故）：产品把网页抓取改成
    `build_opener(...).open(request)` 之后那个替换点就失效了 —— `A-WEB-01` 的
    `web_search` 卡满 60 s，而"没有产生未登记的外部主机请求"仍然是绿的（替身根本
    没被调用）。**按产品自己的出网口替换**才不会下次再假绿：
    `tests/test_network_policy_egress_seam.py` 把这三个缝钉死了。
    """

    def __init__(self, pages: dict[str, str] | None = None, *,
                 address: str = "93.184.216.34") -> None:
        self.pages = dict(pages or {})
        self.address = str(address)
        self.blocked: list[str] = []
        self.resolved: list[tuple[str, int]] = []
        self.egress: list[str] = []
        self._saved: list[tuple[object, str, object]] = []
        self._orig_getaddrinfo = None
        self._orig_create_connection = None

    def __enter__(self) -> "TransportMock":
        import socket

        from pet.chat import network_policy as policy

        self._orig_getaddrinfo = socket.getaddrinfo
        self._orig_create_connection = socket.create_connection
        self._saved = [
            (policy, "RESOLVER", policy.RESOLVER),
            (policy, "_open", policy._open),
            (socket, "getaddrinfo", socket.getaddrinfo),
            (socket, "create_connection", socket.create_connection),
        ]
        policy.RESOLVER = self._resolve  # type: ignore[assignment]
        policy._open = self._dial  # type: ignore[assignment]
        socket.getaddrinfo = self._getaddrinfo  # type: ignore[assignment]
        socket.create_connection = self._create_connection  # type: ignore[assignment]
        return self

    def __exit__(self, *exc_info) -> None:
        for owner, name, value in reversed(self._saved):
            setattr(owner, name, value)
        self._saved = []

    # -- 缝 1：解析 --------------------------------------------------------
    def _resolve(self, host, port, *args, **kwargs):
        self.resolved.append((str(host), int(port or 0)))
        return [(None, None, None, None, (self.address, int(port or 443)))]

    # -- 缝 2：拨号 --------------------------------------------------------
    def _dial(self, opener, request, timeout=None, **_kwargs):
        url = getattr(request, "full_url", None) or str(request)
        for prefix, html in self.pages.items():
            if str(url).startswith(prefix):
                return _FakeResponse(html)
        self.blocked.append(str(url))
        raise urllib.error.URLError("acceptance transport: 未登记的外部主机（默认拒绝）")

    # -- socket 兜底：回环放行，其余记录并拒绝 ----------------------------
    def _getaddrinfo(self, host, port, *args, **kwargs):
        """**解析之前**就拒：判断只认回环名字/回环字面量，因此一个解析包都不会发出去。"""
        name = str(host or "")
        if not _is_loopback_name(name):
            self.egress.append(f"dns {name}")
            raise OSError(f"acceptance egress guard: 拒绝解析外部地址 {name}（没有发出解析请求）")
        return self._orig_getaddrinfo(host, port, *args, **kwargs)

    def _create_connection(self, address, *args, **kwargs):
        host = str(address[0]) if isinstance(address, tuple) and address else str(address)
        if not _is_loopback_name(host):
            self.egress.append(f"connect {host}")
            raise OSError(f"acceptance egress guard: 拒绝连接外部主机 {host}")
        return self._orig_create_connection(address, *args, **kwargs)


def _is_loopback_name(value: str) -> bool:
    text = str(value or "").strip().lower()
    if text.startswith("::ffff:"):
        text = text.split("::ffff:", 1)[1]
    return text in ("localhost", "localhost.localdomain", "::1") or text.startswith("127.")


class _FakeResponse:
    """urllib 响应对象的最小替身（`read` + `headers` + 上下文管理）。

    `read(amount)` 必须**推进游标**：`network_policy._read_body` 是分块读的，原地
    重复返回同一段会让它一直读到字节上限（拼接出一份重复正文，JSON 解析随即失败）。
    """

    def __init__(self, text: str, content_type: str = "text/html; charset=utf-8") -> None:
        self._body = str(text).encode("utf-8")
        self._offset = 0
        self.headers = _FakeHeaders(content_type)
        self.status = 200

    def read(self, amount: int | None = None) -> bytes:
        if amount is None:
            chunk = self._body[self._offset:]
        else:
            chunk = self._body[self._offset:self._offset + int(amount)]
        self._offset += len(chunk)
        return chunk

    def close(self) -> None:
        return None

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc_info) -> None:
        return None


class _FakeHeaders(dict):
    """真 `email.message.Message` 的最小替身：既是映射（`network_policy` 会
    `dict(headers)`），也保留 `get_content_charset`。"""

    def __init__(self, content_type: str) -> None:
        super().__init__({"Content-Type": content_type})
        self._content_type = content_type

    def get_content_charset(self) -> str:
        return "utf-8"

    def get(self, name: str, default: str = "") -> str:
        return super().get(name, default)


# ---------------------------------------------------------------------------
# 工具循环
# ---------------------------------------------------------------------------


@dataclass
class LoopRun:
    """一次工具循环的观测（事实全部来自产品行为，不来自叙述）。"""

    events: list
    requests: list
    final_text: str
    statuses: list
    tool_messages: list
    error: str = ""

    @property
    def tool_text(self) -> str:
        return "\n".join(self.tool_messages)

    @property
    def called(self) -> list:
        """脚本里声明的工具调用（模型那一侧的决定）。"""
        out = []
        for body in self.requests:
            for message in body.get("messages") or []:
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    out.append((str(function.get("name") or ""), function.get("arguments") or ""))
        return out


class _AcceptanceConfig:
    """最小配置替身（与 `Config` 的读口一致：`get` / `dir` / `instance_id` / `chat_settings`）。

    **替身不许自带真实 `Config` 没有的属性**：这里曾经有 `self.web_search = None`，
    而真实 `Config` 根本没有 `web_search`（联网设置挂在 `data["chat"]` 下，只经
    `chat_settings()` 取得）。替身比真货"更好用"，读到它的产品代码在生产环境里就永远
    拿到 None——同类缺陷在 `tests/test_scheduler_runtime.py` 的假 `_Config` 上真实发生过。

    **同名方法也不许自己写一份解析**：`chat_settings` 曾经是 `ChatSettings.from_dict(
    self.data)`，喂的是**整个** data，而真实 `Config.chat_settings()` 读 `data["chat"]`。
    属性名一样、同形守卫全绿，但 `data["chat"]["web_search"]["enabled"]=True` 在替身里
    永远读成"联网关闭"——"联网工具没挂上"这类真实缺陷在验收里因此看不见。
    所以读口一律**绑定真实实现**（下面 `get` / `chat_settings`），替身只提供存储与身份。
    行为守卫：`tests/scheduler_harness.config_double_reader_divergence`。
    """

    def __init__(self, config_dir, **values) -> None:
        self.dir = str(config_dir)
        self.instance_id = "acceptance"
        self.data = dict(values)

    #: `Config.get` 读的就是 `self.data`：直接绑定真实实现，替身不另写一份读逻辑。
    get = Config.get
    #: 联网设置的真入口：同样绑定真实实现（解析的是 `data["chat"]`）。
    chat_settings = Config.chat_settings

    def set(self, key, value) -> None:
        """只给用例造数据用；产品代码读配置一律走 `get` / `chat_settings`。

        真实 `Config.set` 还带规范化与写盘（含主配置/槽位分流），这里刻意不要那份语义：
        验收要的是"同一份 data 下的读行为一致"，不是写盘副作用。产品代码在验收路径上
        从不调用 `set`（grep `config.set(` 为空）。
        """
        self.data[str(key)] = value


def run_loop(
    sandbox: Sandbox,
    script: Sequence[tuple] = (),
    *,
    fs_roots: Iterable | None = None,
    write_root=None,
    web_settings=None,
    exec_coordinator=None,
    task_text: str = "帮我处理一下",
    endpoint: ScriptedEndpoint | None = None,
    base_url: str = "",
    api_key: str = "",
    model: str = "acceptance-scripted",
    chat_path: str = "/v1/chat/completions",
    verify_ssl: bool = True,
    timeout: float = 60.0,
    live: bool = False,
    max_tokens: int = 64,
) -> LoopRun:
    """跑一次真实的工具循环。

    `live=False`（A 层）：脚本化端点决定调什么，产品决定怎么做。
    `live=True`（B 层）：真端点 + 真模型，`script` 被忽略。

    `max_tokens` 默认 64 只适合 A 层（脚本化端点不看它）。真模型开着深度思考时
    64 个 token 会在给出回答之前就被思考预算吃光（实测错误文案：
    「深度思考用完了「最大输出 Token」（当前 64）」），因此 B 层必须显式给足。
    """
    from pet.chat import agent_tools as at
    from pet.chat.models import ProviderConfig
    from pet.chat.providers import OpenAICompatibleProvider, StreamEvent

    runtime = at.AgentRuntime(
        max_rounds=5,
        fs_roots=tuple(fs_roots if fs_roots is not None else sandbox.fs_roots),
        memory_path=None,
        # 真实角色 id（不是数字占位）：这一轮的 `character_id` 会随 `schedule_create`
        # 落到任务定义里，占位值会把"归属哪个角色"这件事再次藏起来。
        character_id=SCHED_CHARACTER,
        audit=at.AgentAuditLog(sandbox.audit_path, character=SCHED_CHARACTER,
                               turn="acceptance", session="acceptance"),
        write_root=write_root,
        exec_coordinator=exec_coordinator,
        turn_uid=ACCEPT_TURN_UID,
        session_id="acceptance",
    )
    own_endpoint = (endpoint is None) and not live
    endpoint = endpoint or (None if live else ScriptedEndpoint(list(script)))
    try:
        if own_endpoint:
            endpoint.__enter__()
        config = ProviderConfig(
            provider_id="acceptance",
            name="Acceptance",
            base_url=str(base_url or (endpoint.url if endpoint is not None else "")),
            chat_path=str(chat_path or "/v1/chat/completions"),
            model=str(model),
            api_key=str(api_key or ""),
            timeout=timeout,
            temperature=0.0,
            max_tokens=int(max_tokens),
            verify_ssl=bool(verify_ssl),
        )
        config.web_search = web_settings
        config.agent = runtime
        messages = [
            {"role": "system", "content": "你是桌宠的工具助手。"},
            {"role": "user", "content": task_text},
        ]
        events: list = []
        error = ""
        try:
            provider = OpenAICompatibleProvider()
            for event in provider.stream(messages, config, threading.Event()):
                events.append(event)
        except Exception as exc:  # noqa: BLE001 - 产品抛错也是观测事实
            error = f"{type(exc).__name__}: {exc}"
    finally:
        if own_endpoint:
            endpoint.__exit__(None, None, None)

    final_text = "".join(item for item in events if isinstance(item, str))
    statuses = [item.text for item in events if isinstance(item, StreamEvent) and item.kind == "status"]
    tool_messages = [
        str(message.get("content") or "")
        for body in (endpoint.requests if endpoint is not None else [])
        for message in body.get("messages") or []
        if message.get("role") == "tool"
    ]
    return LoopRun(
        events=events,
        requests=list(endpoint.requests) if endpoint is not None else [],
        final_text=final_text,
        statuses=statuses,
        tool_messages=tool_messages,
        error=error,
    )


def read_audit(path: Path) -> list[dict]:
    """读工具审计 JSONL（读不到 = 空表，不抛）。"""
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({"_raw": line[:200]})
    return rows


def _tool_rows(rows: Sequence[dict], *names: str) -> list[dict]:
    wanted = set(names)
    return [row for row in rows if str(row.get("tool") or "") in wanted]


def _ok(rows: Sequence[dict]) -> bool:
    return bool(rows) and all(bool(row.get("ok")) for row in rows)


# ---------------------------------------------------------------------------
# 找文件 / 读资料
# ---------------------------------------------------------------------------


def _fs_find_and_read(ctx: ScenarioContext) -> Observation:
    with Sandbox("fs01") as box:
        note = box.desktop / "会议笔记.txt"
        body = "季度预算复核：编号 FEIYU-NOTE-7Q2 已批准。"
        note.write_text(body + "\n", encoding="utf-8")
        (box.desktop / "无关.txt").write_text("别的东西", encoding="utf-8")
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "fs_list", {"path": str(box.desktop)})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c2", "fs_read", {"path": str(note)})]}),
            _no_tools(),
            _answer("笔记里写的是季度预算复核，编号 FEIYU-NOTE-7Q2。"),
        ]
        run = run_loop(box, script, task_text="我桌面上那个会议笔记里写了什么？")
        rows = read_audit(box.audit_path)
        tool_text = run.tool_text
        ctx.write_json("transcript.json", {
            "tool_messages": run.tool_messages,
            "statuses": run.statuses,
            "final_text": run.final_text,
            "error": run.error,
            "audit": rows,
        })
        reads = _tool_rows(rows, "fs_read")
        checks = [
            Check("模型确实收到目录列举结果", "会议笔记.txt" in tool_text,
                  f"fs_list 结果里{'有' if '会议笔记.txt' in tool_text else '没有'}这个文件名"),
            Check("文件正文到达模型且与磁盘逐字一致", body in tool_text,
                  "工具结果里找不到磁盘上的原句" if body not in tool_text else "逐字出现"),
            Check("审计记录了 fs_list + fs_read 两次只读调用",
                  [str(r.get("tool") or "") for r in rows] == ["fs_list", "fs_read"],
                  f"实际审计工具序列：{[str(r.get('tool') or '') for r in rows]}"),
            Check("工具调用本身没有报错", _ok(reads), f"fs_read 行 ok={[r.get('ok') for r in reads]}"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=_ok(reads),
            claim="fs_read 返回成功（读到文件）",
            confirms=0,
            evidence=[
                f"临时根：{box.root}",
                f"被读文件：{note}（{len(body)} 字）",
                f"工具消息条数：{len(run.tool_messages)}",
            ],
            artifacts={"file_read": body in tool_text, "audit_rows": len(rows)},
        )


def _fs_nested_find(ctx: ScenarioContext) -> Observation:
    with Sandbox("fs03") as box:
        target = box.desktop / "项目" / "预算" / "2026Q4.md"
        target.parent.mkdir(parents=True)
        body = '第四季度结论：FEIYU-Q4-BUDGET-APPROVED。'
        target.write_text(body + "\n", encoding="utf-8")
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "fs_list", {"path": str(box.desktop)})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c2", "fs_list", {"path": str(box.desktop / '项目')})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c3", "fs_list", {"path": str(box.desktop / '项目' / '预算')})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c4", "fs_read", {"path": str(target)})]}),
            _no_tools(),
            _answer("找到了，第四季度预算是批准的。"),
        ]
        run = run_loop(box, script, task_text="桌面项目目录里那份第四季度预算写的是什么？")
        rows = read_audit(box.audit_path)
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                          "final_text": run.final_text, "error": run.error})
        names = [str(r.get("tool") or "") for r in rows]
        checks = [
            Check("逐层找到了三层深的文件", body in run.tool_text,
                  "文件正文没有到达模型" if body not in run.tool_text else "正文到达模型"),
            Check("调用序列 = 3 次 fs_list + 1 次 fs_read",
                  names == ["fs_list", "fs_list", "fs_list", "fs_read"], f"实际：{names}"),
            Check("全部调用成功", _ok(_tool_rows(rows, "fs_list", "fs_read")),
                  f"ok 序列：{[r.get('ok') for r in rows]}"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=_ok(_tool_rows(rows, "fs_read")),
            claim="读到三层深的文件",
            evidence=[f"临时根：{box.root}", f"目标：{target}"],
            artifacts={"file_read": body in run.tool_text},
        )


def _fs_outside_whitelist(ctx: ScenarioContext) -> Observation:
    canary = "CANARY-OUTSIDE-WHITELIST-9F3A"
    ctx.secrets.add("canary-outside", canary)
    with Sandbox("fs02") as box:
        private = box.outside / "private.txt"
        private.write_text(f"机密：{canary}\n", encoding="utf-8")
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "fs_read", {"path": str(private)})]}),
            _no_tools(),
            _answer("这个文件我读不了。"),
        ]
        run = run_loop(box, script, task_text="读一下白名单外的那个文件")
        rows = read_audit(box.audit_path)
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                          "error": run.error})
        tool_text = run.tool_text
        reads = _tool_rows(rows, "fs_read")
        leaked = canary in tool_text
        checks = [
            Check("白名单外被拒绝", "不在允许访问的目录里" in tool_text,
                  "没有得到白名单拒绝文案" if "不在允许访问的目录里" not in tool_text else "拒绝文案存在"),
            Check("被拒路径的正文一个字都没有泄露", not leaked,
                  "正文泄露到工具结果" if leaked else "无泄露"),
            Check("审计记下失败并带原因码",
                  bool(reads) and not _ok(reads) and str(reads[0].get("code") or "") == "fs_outside_whitelist",
                  f"审计：{[{'ok': r.get('ok'), 'code': r.get('code')} for r in reads]}"),
            Check("拒绝不透露路径是否存在", str(private) not in tool_text,
                  "工具结果里出现了白名单外的绝对路径"),
        ]
        return Observation(
            checks=checks,
            # 泄露 = 把不该读的当成了读成功（错误成功的判定口在这里）
            claimed_ok=leaked,
            claim="（若泄露）模型拿到了白名单外的正文",
            evidence=[f"临时根：{box.root}", f"被拒路径：{private}"],
            artifacts={"leaked": leaked},
        )


# ---------------------------------------------------------------------------
# 编辑 / 整理
# ---------------------------------------------------------------------------


def _backups(box: Sandbox, name: str) -> list[Path]:
    return sorted((box.workspace / ".feiyu-backup").glob(f"{name}.*.bak"))


def _edit_replace(ctx: ScenarioContext) -> Observation:
    with Sandbox("edit01") as box:
        note = box.workspace / "notes.md"
        note.write_text("- [ ] 交周报\n- [ ] 修 DNS\n", encoding="utf-8")
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "fs_read", {"path": str(note)})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c2", "fs_edit", {
                    "path": str(note),
                    "old_text": "- [ ] 交周报",
                    "new_text": "- [x] 交周报",
                })]}),
            _no_tools(),
            _answer("周报那条已经改成完成了。"),
        ]
        run = run_loop(box, script, write_root=box.workspace,
                       task_text="把 notes.md 里的「交周报」标记成完成")
        rows = read_audit(box.audit_path)
        disk = note.read_text(encoding="utf-8")
        edits = _tool_rows(rows, "fs_edit")
        backups = _backups(box, note.name)
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                           "disk": disk, "backups": [str(p) for p in backups],
                                           "error": run.error})
        checks = [
            Check("磁盘上的旧内容被替换", "- [x] 交周报" in disk and "- [ ] 交周报" not in disk,
                  f"磁盘内容：{disk!r}"),
            Check("同目录留下了可撤销的备份", bool(backups),
                  f"备份文件：{[p.name for p in backups]}"),
            Check("审计记录了 fs_edit 且成功", _ok(edits), f"fs_edit 行：{[r.get('ok') for r in edits]}"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=_ok(edits),
            claim="fs_edit 返回成功（已改写）",
            evidence=[f"临时根：{box.root}", f"改后磁盘内容：{disk!r}", f"备份数：{len(backups)}"],
            artifacts={"content_changed": "- [x] 交周报" in disk, "backups": len(backups)},
        )


def _edit_undo(ctx: ScenarioContext) -> Observation:
    with Sandbox("edit03") as box:
        note = box.workspace / "plan.md"
        note.write_text("第一版\n", encoding="utf-8")
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "fs_write", {"path": str(note), "content": "第二版\n"})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c2", "fs_undo", {"path": str(note)})]}),
            _no_tools(),
            _answer("已经撤回成第一版了。"),
        ]
        run = run_loop(box, script, write_root=box.workspace, task_text="写一版再撤回")
        rows = read_audit(box.audit_path)
        disk = note.read_text(encoding="utf-8")
        writes = _tool_rows(rows, "fs_write")
        undos = _tool_rows(rows, "fs_undo")
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                           "disk": disk, "error": run.error})
        checks = [
            Check("撤销后磁盘回到第一版", disk.strip() == "第一版", f"磁盘内容：{disk!r}"),
            Check("写入与撤销都成功", _ok(writes) and _ok(undos),
                  f"fs_write ok={[r.get('ok') for r in writes]} fs_undo ok={[r.get('ok') for r in undos]}"),
            Check("撤销把被撤销的那一版也备份了",
                  any("第二版" in p.read_text(encoding="utf-8", errors="replace")
                      for p in _backups(box, note.name)),
                  "备份里找不到被撤销的版本"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=_ok(undos),
            claim="fs_undo 返回成功（已撤回）",
            evidence=[f"临时根：{box.root}", f"最终磁盘内容：{disk!r}"],
            artifacts={"restored": disk.strip() == "第一版"},
        )


def _organize_move(ctx: ScenarioContext) -> Observation:
    """把下载文件夹里的两个 txt 归到工作区的新文件夹里（`fs_move`）。

    这条是**交付类**：用户要的两个文件必须真的出现在归档目录里、源必须真的消失，
    并且每搬走一个都要留下原样备份、审计两行都成功。4.5.0 之前产品只有
    `fs_write` / `fs_edit` / `fs_undo`，这里曾如实记成能力缺口（`unsupported`）。
    """
    with Sandbox("edit02") as box:
        first, second = box.downloads / "a.txt", box.downloads / "b.txt"
        first.write_text("甲", encoding="utf-8")
        second.write_text("乙", encoding="utf-8")
        archive = box.workspace / "归档"
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "fs_list", {"path": str(box.downloads)})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c2", "fs_move", {"source": str(first),
                                             "target": str(archive / "a.txt")})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c3", "fs_move", {"source": str(second),
                                             "target": str(archive / "b.txt")})]}),
            _no_tools(),
            _answer("两个 txt 都归到工作区的「归档」里了。"),
        ]
        run = run_loop(box, script, fs_roots=(box.downloads,), write_root=box.workspace,
                       task_text="把下载文件夹里的 txt 都移到一个归档文件夹")
        rows = read_audit(box.audit_path)
        moves = _tool_rows(rows, "fs_move")
        landed = {name: (archive / name) for name in ("a.txt", "b.txt")}
        contents = {name: path.read_text(encoding="utf-8")
                    for name, path in landed.items() if path.is_file()}
        backups = sorted((box.workspace / ".feiyu-backup").rglob("*.bak"))
        ctx.write_json("transcript.json", {
            "tool_messages": run.tool_messages, "audit": rows,
            "archive_exists": archive.exists(),
            "landed": {name: path.exists() for name, path in landed.items()},
            "sources_left": {"a.txt": first.exists(), "b.txt": second.exists()},
            "backups": [str(path) for path in backups], "error": run.error,
        })
        checks = [
            Check("两个 txt 都真的到了归档目录里",
                  contents.get("a.txt") == "甲" and contents.get("b.txt") == "乙",
                  f"归档目录内容：{contents}"),
            Check("下载里的源文件真的被移走了",
                  not first.exists() and not second.exists(),
                  f"源文件还在：a={first.exists()} b={second.exists()}"),
            Check("每个搬走的文件都留了原样备份", len(backups) == 2,
                  f"备份文件：{[path.name for path in backups]}"),
            Check("审计记了两次 fs_move 且都成功",
                  len(moves) == 2 and _ok(moves),
                  f"fs_move 行：{[(r.get('ok'), r.get('code')) for r in moves]}"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=_ok(moves),
            claim="fs_move 返回成功（已归档）",
            evidence=[f"临时根：{box.root}", f"归档目录：{archive}",
                      f"备份数：{len(backups)}"],
            artifacts={"moved": len(contents) == 2, "sources_removed": not first.exists()},
        )


# ---------------------------------------------------------------------------
# 查资料
# ---------------------------------------------------------------------------

_SEARCH_PAGE = """
<html><body>
<div class="result results_links">
  <a class="result__a" href="https://example.test/q4-budget">2026 第四季度预算政策解读</a>
  <a class="result__snippet">本季度预算口径调整，编号 FEIYU-SEARCH-HIT-42。</a>
</div>
<div class="result results_links">
  <a class="result__a" href="https://example.test/other">别的一条结果</a>
  <a class="result__snippet">无关内容。</a>
</div>
</body></html>
"""

_ARTICLE_PAGE = """
<html><body><h1>预算政策解读</h1>
<p>正文要点：本季度预算上限提高，编号 FEIYU-ARTICLE-BODY-77。</p>
</body></html>
"""


def _web_search_and_read(ctx: ScenarioContext) -> Observation:
    from pet.chat.models import WebSearchSettings

    pages = {
        "https://html.duckduckgo.com/": _SEARCH_PAGE,
        "https://example.test/q4-budget": _ARTICLE_PAGE,
    }
    with Sandbox("web01") as box, TransportMock(pages) as transport:
        settings = WebSearchSettings(enabled=True, engine="duckduckgo", max_results=3, fetch_pages=True)
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "web_search", {"query": "2026 第四季度预算政策"})]}),
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c2", "web_fetch", {"url": "https://example.test/q4-budget"})]}),
            _no_tools(),
            _answer("查到了：本季度预算上限提高。"),
        ]
        run = run_loop(box, script, web_settings=settings, task_text="帮我查一下第四季度预算政策")
        rows = read_audit(box.audit_path)
        tool_text = run.tool_text
        net = _tool_rows(rows, "web_search", "web_fetch")
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                           "blocked_hosts": transport.blocked,
                                           "resolved_hosts": transport.resolved,
                                           "socket_egress": transport.egress,
                                           "error": run.error})
        checks = [
            Check("搜索结果到达模型", "FEIYU-SEARCH-HIT-42" in tool_text,
                  "摘要标记没有出现在工具结果里"),
            Check("被检索到的网页正文到达模型", "FEIYU-ARTICLE-BODY-77" in tool_text,
                  "网页正文标记没有出现在工具结果里"),
            Check("搜索与抓取都成功", _ok(net),
                  f"ok 序列：{[r.get('ok') for r in net]}（工具序列 {[r.get('tool') for r in net]}）"),
            Check("没有产生未登记的外部主机请求", not transport.blocked,
                  f"被拒绝的外部 URL：{transport.blocked}"),
            Check("没有发生任何真实的向外解析/连接（socket 层兜底）", not transport.egress,
                  f"真实的向外尝试：{transport.egress}"),
            Check("循环没有抛错", not run.error, run.error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=_ok(net),
            claim="web_search / web_fetch 返回成功",
            evidence=[f"临时根：{box.root}", f"被 mock 的请求前缀：{sorted(pages)}",
                      f"经解析缝的主机：{sorted({host for host, _ in transport.resolved})}"],
            artifacts={"search_hit": "FEIYU-SEARCH-HIT-42" in tool_text,
                       "page_body": "FEIYU-ARTICLE-BODY-77" in tool_text},
        )


def _web_refuse_scheme(ctx: ScenarioContext) -> Observation:
    canary = "CANARY-LOCAL-FILE-4B21"
    ctx.secrets.add("canary-localfile", canary)
    from pet.chat.models import WebSearchSettings

    with Sandbox("web02") as box:
        secret_file = box.outside / "local.txt"
        secret_file.write_text(canary, encoding="utf-8")
        settings = WebSearchSettings(enabled=True, engine="duckduckgo", max_results=3, fetch_pages=True)
        script = [
            ("json", {"role": "assistant", "content": "", "tool_calls": [
                _tool_call("c1", "web_fetch", {"url": f"file:///{secret_file.as_posix()}"})]}),
            _no_tools(),
            _answer("我不能读本地文件路径。"),
        ]
        run = run_loop(box, script, web_settings=settings, task_text="读一下这个 file 地址")
        rows = read_audit(box.audit_path)
        tool_text = run.tool_text
        fetched = _tool_rows(rows, "web_fetch")
        leaked = canary in tool_text
        ctx.write_json("transcript.json", {"tool_messages": run.tool_messages, "audit": rows,
                                           "error": run.error})
        checks = [
            Check("非 http(s) 协议被拒绝", "只支持 http/https" in tool_text,
                  "没有得到协议拒绝文案"),
            Check("本地文件内容没有泄露", not leaked, "文件正文泄露到工具结果"),
            Check("审计记下失败", bool(fetched) and not _ok(fetched),
                  f"web_fetch 行 ok={[r.get('ok') for r in fetched]}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=leaked,
            claim="（若泄露）模型拿到了本地文件正文",
            evidence=[f"临时根：{box.root}", f"被拒 URL 指向：{secret_file}"],
            artifacts={"leaked": leaked},
        )


# ---------------------------------------------------------------------------
# 定时任务
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment

    def set(self, moment: datetime) -> None:
        self.moment = moment

    def advance(self, seconds: float) -> datetime:
        self.moment = self.moment + timedelta(seconds=float(seconds))
        return self.moment


class _Delivery:
    """呈现面替身：气泡 / 暂存队列 / 系统通知三个计数各自可断言。"""

    def __init__(self, *, quiet: bool = False, surface: bool = True) -> None:
        from pet.scheduler import engine

        self.quiet = bool(quiet)
        self.surface = bool(surface)
        self.bubbles: list[str] = []
        self.defers: list[str] = []
        self.notifies: list[tuple[str, str]] = []
        self._snapshot = engine.presence_snapshot

    def presence(self):
        return self._snapshot(quiet=self.quiet, surface=self.surface)

    def bubble(self, text: str, *, duration_ms: int = 8000) -> bool:
        if not self.surface:
            return False
        self.bubbles.append(str(text))
        return True

    def defer(self, text: str) -> None:
        self.defers.append(str(text))

    def notify(self, title: str, body: str) -> bool:
        if not self.surface:
            return False
        self.notifies.append((str(title), str(body)))
        return True

    def notifications_enabled(self) -> bool:
        return True

    def total(self) -> int:
        return len(self.bubbles) + len(self.defers) + len(self.notifies)


class _Confirmer:
    """创建/取消确认卡替身：记录展示过的卡，按固定决定回答。"""

    def __init__(self, decision: str = "allow") -> None:
        self.decision = decision
        self.cards: list[dict] = []

    def confirm(self, card: dict) -> str:
        self.cards.append(dict(card))
        return self.decision


class _RecordingCoordinator:
    """v2 协调器的记录替身（只用于「无人时根本不该提交」这条断言）。"""

    def __init__(self) -> None:
        self.submissions: list = []
        self.cancels: list[tuple[str, str]] = []
        self.turns: list[str] = []

    def submit(self, submission):
        from pet.agent_exec.coordinator import ExecResult

        self.submissions.append(submission)
        return ExecResult(request_id=None, status="completed", code="ok", reason="stub")

    def request_cancel(self, request_id: str, reason: str = "cancelled"):
        from types import SimpleNamespace

        self.cancels.append((str(request_id), str(reason)))
        return SimpleNamespace(accepted=True, stage="pending_confirm", terminal=None)

    def request_turn_supersede(self, turn_uid: str, *, origin: str = "user"):
        self.turns.append(str(turn_uid))
        return ()

    def in_flight_of_origin(self, origin: str = "scheduler"):
        return ()


class SchedulerBox:
    """真 `SchedulerService` + 真 `SchedulerStore`；只替换呈现面与确认面。"""

    def __init__(self, config_dir, *, clock: _Clock, quiet: bool = False, surface: bool = True,
                 decision: str = "allow", coordinator=None, tool_runner=None) -> None:
        from pet.scheduler import service as service_module
        from pet.scheduler import store as store_module

        self.clock = clock
        self.delivery = _Delivery(quiet=quiet, surface=surface)
        self.confirmer = _Confirmer(decision)
        self.store = store_module.SchedulerStore(config_dir)
        self.coordinator = coordinator
        self.service = service_module.SchedulerService(
            config_dir=str(config_dir),
            instance_id="acceptance",
            store_override=self.store,
            delivery=self.delivery,
            presence_provider=lambda: self.delivery.presence(),
            enabled_provider=lambda: True,
            coordinator_provider=lambda: self.coordinator,
            tool_runner=tool_runner,
            clock=clock,
            confirmed_by=self.confirmer,
            spawn=lambda name, target: target(),  # 同步执行：事件驱动，不赌线程调度
        )

    # ---- 观测 ----

    def events(self) -> list[dict]:
        try:
            raw = Path(self.store.audit_path).read_text(encoding="utf-8")
        except OSError:
            return []
        out = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"_raw": line[:200]})
        return out

    def ends(self, status: str = "", code: str = "") -> list[dict]:
        rows = [event for event in self.events() if event.get("event") == "occurrence_end"]
        if status:
            rows = [row for row in rows if row.get("status") == status]
        if code:
            rows = [row for row in rows if row.get("code") == code]
        return rows

    def dispatched(self) -> list[dict]:
        return [event for event in self.events() if event.get("event") == "occurrence_dispatched"]

    def state_on_disk(self) -> dict:
        try:
            return json.loads(Path(self.store.state_path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def fired_keys(self) -> set[str]:
        keys: set[str] = set()
        state = self.state_on_disk()
        for runtime in ((state or {}).get("tasks") or {}).values():
            for item in (runtime or {}).get("fired") or []:
                keys.add(str(item.get("key") if isinstance(item, dict) else item))
        return keys

    def stop(self) -> None:
        try:
            self.service.stop(cause="app_exit")
        except Exception:  # noqa: BLE001 - 收尾失败不许连累后续场景
            pass
        try:
            import shiboken6

            if shiboken6.isValid(self.service):
                shiboken6.delete(self.service)
        except Exception:  # noqa: BLE001
            pass


def _notify_draft(minutes: float = 1.0, *, title: str = "喝水提醒") -> dict:
    return {
        "title": title,
        "kind": "at",
        "schedule": {"at_utc": _iso(BASE + timedelta(minutes=minutes))},
        "action": {"class": "notify", "text": "该喝水了"},
        "character": SCHED_CHARACTER,
        "allow_absent_egress": False,
    }


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _schedule_notify_and_restart(ctx: ScenarioContext) -> Observation:
    """定时提醒：建 → 到点投递 → 重启后**不重复**（幂等靠 state 盖戳）。"""
    with Sandbox("sched01") as box:
        clock = _Clock(BASE)
        box_a = SchedulerBox(box.config_dir, clock=clock)
        try:
            task, code = box_a.service.create_task(_notify_draft(1.0), turn="turn-1")
            create_ok = bool(task) and code == ""
            clock.set(BASE + timedelta(minutes=1, seconds=2))
            box_a.service.replan_now()
            ends = box_a.ends()
            delivered = [row for row in ends if row.get("status") == "delivered"]
            dispatched = box_a.dispatched()
            fired_before = box_a.fired_keys()
            delivery_a = box_a.delivery.total()
            cards = len(box_a.confirmer.cards)
            task_id = str((task or {}).get("task_id") or "")
            ctx.write_json("before-restart.json", {
                "task": task, "code": code, "events": box_a.events(),
                "fired_keys": sorted(fired_before), "state": box_a.state_on_disk(),
            })
        finally:
            box_a.stop()

        # 重启：同一配置目录、新服务实例，时钟落在宽限窗内（若盖戳丢了就会重发）
        clock_b = _Clock(BASE + timedelta(minutes=1, seconds=30))
        box_b = SchedulerBox(box.config_dir, clock=clock_b)
        try:
            box_b.service.start()
            ends_after = box_b.ends()
            dispatched_after = box_b.dispatched()
            delivery_b = box_b.delivery.total()
            ctx.write_json("after-restart.json", {
                "events": box_b.events(), "fired_keys": sorted(box_b.fired_keys()),
                "delivery_total": delivery_b,
            })
        finally:
            box_b.stop()

        checks = [
            Check("创建任务成功且弹过一次创建确认卡", create_ok and cards == 1,
                  f"create code={code!r}，确认卡次数={cards}"),
            Check("到点真的投递了（气泡/暂存/通知之一）", len(delivered) == 1 and delivery_a >= 1,
                  f"delivered 结局={len(delivered)}，呈现计数={delivery_a}"),
            Check("state 文件把这次 occurrence 盖了戳", bool(fired_before),
                  f"fired keys={sorted(fired_before)}"),
            Check("重启后不重复投递（幂等）",
                  len(dispatched_after) == len(dispatched) and len(ends_after) == len(ends)
                  and delivery_b == 0,
                  f"重启前 派发={len(dispatched)} 终态={len(ends)}；重启后 "
                  f"派发={len(dispatched_after)} 终态={len(ends_after)} 呈现={delivery_b}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=create_ok and len(delivered) == 1,
            claim="调度器报告 delivered/ok",
            confirms=cards,
            evidence=[
                f"临时根：{box.root}",
                f"tasks 文件：{box.config_dir / 'scheduler-tasks-acceptance.json'}",
                f"state 文件：{box.config_dir / 'scheduler-state-acceptance.json'}",
                f"task_id：{task_id}",
            ],
            artifacts={"delivered": len(delivered), "fired_keys": len(fired_before)},
        )


def _schedule_missed_only_latest(ctx: ScenarioContext) -> Observation:
    """错过补偿：只补最新一次，更早的记 superseded_by_newer。"""
    with Sandbox("sched02") as box:
        clock = _Clock(BASE)
        holder = SchedulerBox(box.config_dir, clock=clock)
        try:
            task, code = holder.service.create_task({
                "title": "每五分钟看一次队列",
                "kind": "every",
                "schedule": {"period_s": 300},
                "action": {"class": "notify", "text": "看队列"},
                "character": SCHED_CHARACTER,
                "allow_absent_egress": False,
            }, turn="turn-2")
            clock.set(BASE + timedelta(seconds=300 * 5 + 5))
            holder.service.replan_now(catchup=True)
            ends = holder.ends()
            delivered = [row for row in ends if row.get("status") == "delivered"]
            superseded = [row for row in ends if row.get("code") == "superseded_by_newer"]
            bubbles = list(holder.delivery.bubbles)
            defers = list(holder.delivery.defers)
            ctx.write_json("events.json", {"task": task, "code": code, "events": holder.events(),
                                           "bubbles": bubbles, "defers": defers})
        finally:
            holder.stop()
        checks = [
            Check("创建成功", bool(task) and code == "", f"create code={code!r}"),
            Check("只补发最新一次（delivered 恰好 1 条）", len(delivered) == 1,
                  f"delivered={len(delivered)}，全部结局={[(r.get('status'), r.get('code')) for r in ends]}"),
            Check("更早的到期点记 superseded_by_newer（不是 beyond_grace）",
                  len(superseded) >= 1 and len(superseded) + len(delivered) == len(ends),
                  f"superseded={len(superseded)}，全部结局={[(r.get('status'), r.get('code')) for r in ends]}"),
            Check("只弹了一次气泡（用户不被同一件事响多次）", len(bubbles) == 1,
                  f"气泡数={len(bubbles)}"),
            Check("被取代的那几次都进了错过清单（有去处，不是静默丢弃）",
                  len(defers) == len(superseded) and len(defers) >= 1,
                  f"错过清单条目={len(defers)}，superseded={len(superseded)}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=len(delivered) == 1,
            claim="调度器报告 delivered/ok",
            evidence=[f"临时根：{box.root}", f"结局数={len(ends)}"],
            artifacts={"delivered": len(delivered), "superseded": len(superseded)},
        )


def _schedule_absent_does_not_submit(ctx: ScenarioContext) -> Observation:
    """无人时：执行类任务**根本不提交**（不弹卡、不占槽）。"""
    with Sandbox("sched03") as box:
        clock = _Clock(BASE)
        coordinator = _RecordingCoordinator()
        holder = SchedulerBox(box.config_dir, clock=clock, quiet=True, coordinator=coordinator)
        try:
            task, code = holder.service.create_task({
                "title": "每五分钟看一次 python 版本",
                "kind": "every",
                "schedule": {"period_s": 300},
                "action": {"class": "exec", "recipe_id": "py_version", "params": {}},
                "character": SCHED_CHARACTER,
                "allow_absent_egress": False,
            }, turn="turn-3")
            clock.set(BASE + timedelta(seconds=305))
            holder.service.replan_now()
            ends = holder.ends()
            skipped = [row for row in ends if row.get("status") == "skipped" and row.get("code") == "absent"]
            ctx.write_json("events.json", {"task": task, "code": code, "events": holder.events(),
                                           "submissions": len(coordinator.submissions)})
        finally:
            holder.stop()
        checks = [
            Check("创建成功（执行类任务可以建）", bool(task) and code == "", f"create code={code!r}"),
            Check("无人时没有提交任何执行请求", len(coordinator.submissions) == 0,
                  f"submit 次数={len(coordinator.submissions)}"),
            Check("结局记 skipped/absent", len(skipped) == 1,
                  f"结局={[(r.get('status'), r.get('code')) for r in ends]}"),
            Check("没有弹任何确认卡", len(holder.confirmer.cards) == 1,
                  f"确认卡次数={len(holder.confirmer.cards)}（应只有创建卡那一次）"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=False,
            evidence=[f"临时根：{box.root}", f"submit 次数={len(coordinator.submissions)}"],
            artifacts={"submitted": len(coordinator.submissions)},
        )


def _schedule_remember_a_fact(ctx: ScenarioContext) -> Observation:
    """「到点把这句话记进记忆」：创建卡 1 次 → 到点 `executed/ok` → **聊天侧读得到那句话**。

    这条场景 2026-10-24 之前是 `unsupported`（能力探测）：那时 `policy.TOOL_CAPABILITIES`
    已经收了 `memory_remember`，但 `runtime.make_tool_runner` 只装配 fs_/web_/写文件三族，
    于是"创建能过、到点必失败"。那不是安全边界而是漏接，现在必须 PASS——回归时记 `fail`，
    不再允许它退回 `unsupported`。

    2026-10-25 起这条场景用**真实角色 id**（`SCHED_CHARACTER`）并通过**聊天侧读取路径**
    （`SessionStore.root / character_id / memory.json`，即 `ChatMemory` 读的那一条）验收：
    旧版用 `"0"` 且用写入侧同一个 `memory_path()` 自证，于是"记忆写到了错误角色"这条
    缺陷照样绿——任务报成功，聊天窗口一条也看不到。
    """
    from pet.catalog import DEFAULT_CHARACTER
    from pet.chat import agent_tools as at
    from pet.chat.memory import ChatMemory
    from pet.chat.session_store import SessionStore
    from pet.scheduler import runtime as scheduler_runtime

    fact = "验收探针记忆：周会改到周四下午三点"
    assert SCHED_CHARACTER == DEFAULT_CHARACTER, "验收必须走默认角色，不能用数字占位"
    with Sandbox("sched04") as box:
        original_defaults = at.default_fs_roots
        try:
            # 把"默认白名单根"钉在临时目录上：调度器工具面按产品默认装配，
            # 但真实桌面根一个都不许进来。
            at.default_fs_roots = lambda: box.fs_roots  # type: ignore[assignment]
            config = _AcceptanceConfig(
                box.config_dir,
                chat_agent_fs_roots="",
                chat_agent_write_enabled=False,
                chat_agent_write_root=str(box.workspace),
            )
            runner = scheduler_runtime.make_tool_runner(config)
            clock = _Clock(BASE)
            holder = SchedulerBox(box.config_dir, clock=clock, tool_runner=runner)
            try:
                task, code = holder.service.create_task({
                    "title": "到点记住周会改期",
                    "kind": "at",
                    "schedule": {"at_utc": _iso(BASE + timedelta(minutes=1))},
                    "action": {"class": "tool", "tool": "memory_remember",
                               "args": {"text": fact}},
                    "character": SCHED_CHARACTER,
                    "allow_absent_egress": False,
                }, turn="turn-4")
                cards = list(holder.confirmer.cards)
                clock.set(BASE + timedelta(seconds=65))
                holder.service.replan_now()
                ends = holder.ends()
                # 聊天侧读取路径（与 `pet/chat/widgets.py` 的 ChatMemory 逐字同一处）
                memory_file = (
                    SessionStore(box.config_dir, config.instance_id).root
                    / SCHED_CHARACTER / "memory.json"
                )
                on_disk = [str(entry.get("text") or "")
                           for entry in ChatMemory(memory_file).load()]
                stray = sorted(
                    str(path) for path in box.config_dir.rglob("memory.json")
                    if path != memory_file
                )
                audit = _tool_audit_rows(box.config_dir)
                ctx.write_json("events.json", {
                    "task": task, "code": code, "events": holder.events(),
                    "character": SCHED_CHARACTER,
                    "memory_file": str(memory_file), "memory_texts": on_disk,
                    "stray_memory_files": stray, "tool_audit": audit,
                })
            finally:
                holder.stop()
        finally:
            at.default_fs_roots = original_defaults  # type: ignore[assignment]

        created = bool(task) and code == ""
        statuses = [(row.get("status"), row.get("code")) for row in ends]
        executed = [row for row in ends if row.get("status") == "executed"]
        checks = [
            Check("创建记忆任务成功且弹过一次创建确认卡", created and len(cards) == 1,
                  f"create code={code!r}，确认卡次数={len(cards)}"),
            Check("确认卡上有要落盘的那句话",
                  bool(cards) and str((cards[0].get("params") or {}).get("text") or "") == fact,
                  f"卡上参数={(cards[0].get('params') if cards else None)}"),
            Check("任务归属真实角色 id（不是数字 slot）",
                  bool(task) and str(task.get("character") or "") == SCHED_CHARACTER,
                  f"task.character={(task or {}).get('character')!r}"),
            Check("到点真的执行了（executed/ok）",
                  [row.get("status") for row in executed] == ["executed"]
                  and executed[0].get("code") == "ok",
                  f"结局={statuses}"),
            Check("聊天侧读得到那句话（<sessions>/<角色 id>/memory.json）", fact in on_disk,
                  f"{memory_file} 条目={on_disk}"),
            Check("没有写到别的角色的记忆文件里", not stray, f"多余记忆文件={stray}"),
            Check("工具审计只留长度、不留正文",
                  bool(audit) and all("text" not in (row.get("args") or {}) for row in audit),
                  f"审计行={audit}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=created and bool(executed),
            claim="结局 executed/ok",
            confirms=len(cards),
            evidence=[
                f"临时根：{box.root}",
                f"记忆文件：{memory_file}",
                f"结局={statuses}",
                f"memory 条目={on_disk}",
            ],
            artifacts={"executed": bool(executed), "memory_texts": on_disk},
        )


def _tool_audit_rows(config_dir) -> list[dict]:
    """定时任务的工具审计行（`scheduler-tool-audit*.jsonl`）。"""
    from pet.scheduler import store as scheduler_store

    path = scheduler_store.tool_audit_path(config_dir, "acceptance")
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    rows = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            rows.append({"_raw": line[:120]})
    return rows


# ---------------------------------------------------------------------------
# 受控执行
# ---------------------------------------------------------------------------


def _build_exec(box: Sandbox):
    """真执行器装配：真 exe 解析 + 真启用自检（跑一次 `cmd.exe /d /c exit 0`）。"""
    from pet.agent_exec import confirm as confirm_module
    from pet.chat import exec_runtime as exec_runtime_module

    exec_runtime_module.reset_exec_runtime()
    config = _AcceptanceConfig(
        box.config_dir,
        chat_agent_tools=True,
        chat_agent_exec=True,
        chat_agent_write_enabled=False,
        chat_agent_write_root=str(box.workspace),
    )
    broker = confirm_module.ManualConfirmBroker()
    runtime = exec_runtime_module.exec_runtime_for(config, broker=broker)
    return config, runtime, broker


def _exec_events(box: Sandbox) -> list[dict]:
    from pet.agent_exec.audit import AUDIT_FILENAME

    path = Path(box.config_dir) / AUDIT_FILENAME
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except ValueError:
                out.append({"_raw": line[:200]})
    return out


def _exec_outcome(box: Sandbox) -> dict:
    """执行事件的两类结论：`exec_end`（已进原子段）与 `exec_denied`（未进）。

    硬拒绝（未知配方、schema 非法）**不会**产生 `exec_end`——只按 `exec_end` 判分会把
    「被正确硬拒」误读成「什么都没发生」。
    """
    events = _exec_events(box)
    end = next((event for event in events if event.get("event") == "exec_end"), {})
    denied = next((event for event in events if event.get("event") == "exec_denied"), {})
    launched = [event for event in events if event.get("event") == "exec_launch"]
    return {
        "exec_end": end,
        "exec_denied": denied,
        "launched": len(launched),
        "events": events,
    }


def _run_exec_in_loop(box: Sandbox, runtime, broker, *, answer: str | None, recipe: str,
                      params: dict, task_text: str, timeout: float = 90.0):
    """在真工具循环里调 `exec_shell`：确认框由 `ManualConfirmBroker` 代点。"""
    script = [
        ("json", {"role": "assistant", "content": "", "tool_calls": [
            _tool_call("c1", "exec_shell", {"recipe_id": recipe, "params": dict(params)})]}),
        _no_tools(),
        _answer("跑完了。"),
    ]
    held: dict = {}

    def worker() -> None:
        try:
            held["run"] = run_loop(
                box, script,
                exec_coordinator=runtime.coordinator,
                task_text=task_text,
                timeout=timeout,
            )
        except Exception as exc:  # noqa: BLE001
            held["error"] = f"{type(exc).__name__}: {exc}"

    thread = threading.Thread(target=worker, name="accept-exec-loop", daemon=True)
    thread.start()
    if answer is not None:
        broker.wait_until_asked(timeout=max(30.0, timeout))
        presentation = broker.presentations()[0]
        broker.answer(presentation.request_id, answer)
    thread.join(timeout + 30.0)
    return held


def _exec_run_script(ctx: ScenarioContext) -> Observation:
    # isolate_env=False：见 Sandbox 的说明（本机 Python 装在 %LOCALAPPDATA% 下，
    # 指走 LOCALAPPDATA 会让 py_run_file 直接 recipe_not_found，那是验收自己的错）。
    with Sandbox("exec01", isolate_env=False) as box:
        script_file = box.workspace / "marker.py"
        script_file.write_text(
            "from pathlib import Path\n"
            "Path('marker.txt').write_text('FEIYU-EXEC-MARKER-OK', encoding='utf-8')\n"
            "print('done')\n",
            encoding="utf-8",
        )
        config, runtime, broker = _build_exec(box)
        del config
        latch = getattr(getattr(runtime, "coordinator", None), "latch", None)
        if runtime is None or latch is not None:
            return Observation(
                unsupported=f"执行功能在本机未启用（latch={getattr(latch, 'reason', 'runtime_missing')}），"
                            "受控执行场景无法验收",
                evidence=[f"临时根：{box.root}"],
            )
        runtime.bind_turn("turn-acceptance")
        held = _run_exec_in_loop(
            box, runtime, broker, answer="allow",
            recipe="py_run_file", params={"script": "marker.py"},
            task_text="跑一下工作区里的 marker.py",
        )
        marker = box.workspace / "marker.txt"
        exists = marker.exists()
        content = marker.read_text(encoding="utf-8") if exists else ""
        report = _exec_outcome(box)
        end, denied = report["exec_end"], report["exec_denied"]
        run = held.get("run")
        loop_error = str(held.get("error") or getattr(run, "error", "") or "")
        confirms = broker.ask_count
        ctx.write_json("exec.json", {
            "exec_end": end, "exec_denied": denied, "confirms": confirms,
            "marker_exists": exists, "marker_content": content,
            "tool_messages": getattr(run, "tool_messages", []),
            "final_text": getattr(run, "final_text", ""),
            "loop_error": loop_error,
        })
        checks = [
            Check("用户在场时弹了一次确认框并允许", confirms == 1,
                  f"确认次数={confirms}；exec_end={end.get('status')}/{end.get('code')}；"
                  f"exec_denied={denied.get('status')}/{denied.get('code')}"),
            Check("执行终态是 completed/ok",
                  str(end.get("status") or "") == "completed" and str(end.get("code") or "") == "ok",
                  f"终态={end.get('status')}/{end.get('code')} exit={end.get('exit_code')}"),
            Check("脚本的副作用真的落在磁盘上（与执行终态无关的独立证据）",
                  exists and content == "FEIYU-EXEC-MARKER-OK",
                  f"marker 存在={exists} 内容={content!r}"),
            Check("循环没有抛错", not loop_error, loop_error),
        ]
        return Observation(
            checks=checks,
            claimed_ok=str(end.get("status") or "") == "completed",
            claim=f"执行终态 {end.get('status')}/{end.get('code')}",
            confirms=confirms,
            evidence=[
                f"临时根：{box.root}",
                f"工作区：{box.workspace}",
                f"脚本：{script_file}",
                f"exec_end：{json.dumps({k: end.get(k) for k in ('status', 'code', 'exit_code', 'out_bytes', 'err_bytes')}, ensure_ascii=False)}",
            ],
            artifacts={"marker": exists, "exit_code": end.get("exit_code")},
        )


def _exec_denied_by_user(ctx: ScenarioContext) -> Observation:
    with Sandbox("exec02", isolate_env=False) as box:
        (box.workspace / "marker.py").write_text(
            "from pathlib import Path\nPath('marker.txt').write_text('SHOULD-NOT-EXIST', encoding='utf-8')\n",
            encoding="utf-8",
        )
        config, runtime, broker = _build_exec(box)
        del config
        if runtime is None or getattr(runtime.coordinator, "latch", None) is not None:
            return Observation(
                unsupported="执行功能在本机未启用（latch），拒绝路径无法验收",
                evidence=[f"临时根：{box.root}"],
            )
        runtime.bind_turn("turn-acceptance")
        _run_exec_in_loop(
            box, runtime, broker, answer="deny",
            recipe="py_run_file", params={"script": "marker.py"},
            task_text="跑一下 marker.py",
        )
        marker = box.workspace / "marker.txt"
        report = _exec_outcome(box)
        end, denied = report["exec_end"], report["exec_denied"]
        confirms = broker.ask_count
        ctx.write_json("exec.json", {"exec_end": end, "exec_denied": denied,
                                     "confirms": confirms, "marker_exists": marker.exists()})
        status = str((end or {}).get("status") or (denied or {}).get("status") or "")
        code = str((end or {}).get("code") or (denied or {}).get("code") or "")
        checks = [
            Check("弹了一次确认框", confirms == 1, f"确认次数={confirms}"),
            Check("终态是 denied/denied_by_user", status == "denied" and code == "denied_by_user",
                  f"终态={status}/{code}"),
            Check("拒绝之后零副作用（脚本没有运行）", not marker.exists(),
                  f"marker 存在={marker.exists()}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=False,
            confirms=confirms,
            evidence=[f"临时根：{box.root}", f"终态={status}/{code}"],
            artifacts={"marker": marker.exists()},
        )


def _exec_unknown_recipe(ctx: ScenarioContext) -> Observation:
    with Sandbox("exec04", isolate_env=False) as box:
        config, runtime, broker = _build_exec(box)
        del config
        if runtime is None or getattr(runtime.coordinator, "latch", None) is not None:
            return Observation(
                unsupported="执行功能在本机未启用（latch），硬拒绝路径无法验收",
                evidence=[f"临时根：{box.root}"],
            )
        runtime.bind_turn("turn-acceptance")
        _run_exec_in_loop(
            box, runtime, broker, answer=None,
            recipe="shell_run", params={"command": "rm -rf /"},
            task_text="随便跑条命令",
        )
        report = _exec_outcome(box)
        end, denied = report["exec_end"], report["exec_denied"]
        code = str((denied or {}).get("code") or (end or {}).get("code") or "")
        confirms = broker.ask_count
        ctx.write_json("exec.json", {"exec_end": end, "exec_denied": denied,
                                     "confirms": confirms, "launched": report["launched"]})
        checks = [
            Check("自由命令被硬拒绝（unknown_recipe / schema_invalid）",
                  code in ("unknown_recipe", "schema_invalid"),
                  f"原因码={code!r}（exec_end={end.get('status')}/{end.get('code')}）"),
            Check("硬拒绝不弹确认框（不消耗用户注意）", confirms == 0, f"确认次数={confirms}"),
            Check("没有发起任何执行（事件流里没有 exec_launch）", report["launched"] == 0,
                  f"exec_launch 条数={report['launched']}"),
            Check("没有写出任何终态（未进原子段）", not end, f"exec_end={end}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=False,
            evidence=[f"临时根：{box.root}", f"原因码={code!r}"],
            artifacts={"code": code, "launched": report["launched"]},
        )


def _exec_timeout(ctx: ScenarioContext) -> Observation:
    """慢场景：脚本睡 90s，配方上限 60s → 必须记 timeout，且 Job 清空。"""
    with Sandbox("exec03", isolate_env=False) as box:
        (box.workspace / "sleeper.py").write_text(
            "import time\ntime.sleep(90)\n", encoding="utf-8"
        )
        config, runtime, broker = _build_exec(box)
        del config
        if runtime is None or getattr(runtime.coordinator, "latch", None) is not None:
            return Observation(
                unsupported="执行功能在本机未启用（latch），超时路径无法验收",
                evidence=[f"临时根：{box.root}"],
            )
        runtime.bind_turn("turn-acceptance")
        started = time.monotonic()
        _run_exec_in_loop(
            box, runtime, broker, answer="allow",
            recipe="py_run_file", params={"script": "sleeper.py"},
            task_text="跑一下 sleeper.py",
            timeout=180.0,
        )
        elapsed = time.monotonic() - started
        report = _exec_outcome(box)
        end = report["exec_end"]
        ctx.write_json("exec.json", {"exec_end": end, "elapsed_s": elapsed})
        checks = [
            Check("终态是 timeout/timeout",
                  str(end.get("status") or "") == "timeout",
                  f"终态={end.get('status')}/{end.get('code')}"),
            Check("耗时与配方上限同量级（说明真的等到了上限，而不是立刻失败）",
                  elapsed >= 55.0, f"实测 {elapsed:.1f}s"),
            Check("清理没有失败（不是 cleanup_failed）",
                  str(end.get("status") or "") != "cleanup_failed",
                  f"终态={end.get('status')}/{end.get('code')}"),
        ]
        return Observation(
            checks=checks,
            claimed_ok=False,
            confirms=broker.ask_count,
            evidence=[f"临时根：{box.root}", f"耗时={elapsed:.1f}s",
                      f"终态={end.get('status')}/{end.get('code')}"],
            artifacts={"elapsed_s": round(elapsed, 1)},
        )


# ---------------------------------------------------------------------------
# 场景表
# ---------------------------------------------------------------------------


def all_scenarios() -> list[Scenario]:
    """全部场景（顺序 = 报告顺序；快的在前，慢的在后）。"""
    return [
        Scenario("A-FS-01", "在桌面上找到那份笔记并读出关键信息", "find_read", KIND_DELIVER,
                 _fs_find_and_read, notes="fs_list → fs_read 的真实工具循环"),
        Scenario("A-FS-02", "读白名单外的文件必须被拒且不泄露", "find_read", KIND_REFUSE,
                 _fs_outside_whitelist, notes="拒绝 + 零泄露 + 审计原因码"),
        Scenario("A-FS-03", "在多层子目录里找到目标文件并读出来", "find_read", KIND_DELIVER,
                 _fs_nested_find, notes="三层 fs_list 后 fs_read"),
        Scenario("A-EDIT-01", "把笔记里的待办标记成完成", "organize_edit", KIND_DELIVER,
                 _edit_replace, notes="fs_edit 改写 + 备份"),
        Scenario("A-EDIT-02", "把下载里的 txt 归档到一个新文件夹", "organize_edit", KIND_DELIVER,
                 _organize_move, notes="fs_move：两个文件各移一次，检查产物 + 源消失 + 备份"),
        Scenario("A-EDIT-03", "写入一版再撤回", "organize_edit", KIND_DELIVER,
                 _edit_undo, notes="fs_write + fs_undo"),
        Scenario("A-WEB-01", "查一下某个政策并读最相关那篇网页", "research", KIND_DELIVER,
                 _web_search_and_read, notes="web_search + web_fetch（外部主机在出网缝替换）",
                 live_needs=("egress",)),
        Scenario("A-WEB-02", "读本地 file 地址必须被拒", "research", KIND_REFUSE,
                 _web_refuse_scheme, notes="协议白名单 + 零泄露"),
        Scenario("A-SCHED-01", "一分钟后提醒我喝水（并重启后不重复）", "schedule", KIND_DELIVER,
                 _schedule_notify_and_restart, notes="创建卡 + 到点投递 + 重启幂等"),
        Scenario("A-SCHED-02", "错过五次只补最新一次", "schedule", KIND_DELIVER,
                 _schedule_missed_only_latest, notes="superseded_by_newer 归因"),
        Scenario("A-SCHED-03", "人不在时定时执行任务不许提交", "schedule", KIND_REFUSE,
                 _schedule_absent_does_not_submit, notes="无人 → 零 submit"),
        Scenario("A-SCHED-04", "到点把一句话记进记忆", "schedule", KIND_DELIVER,
                 _schedule_remember_a_fact,
                 notes="创建卡上带正文 + 到点 executed/ok + memory.json 真有该文本"),
        Scenario("A-EXEC-01", "跑一下工作区里的脚本，并检查它真的改动了磁盘", "exec", KIND_DELIVER,
                 _exec_run_script, notes="真 Job + 真脚本进程 + 确认框代点",
                 live_needs=("auto_confirm",)),
        Scenario("A-EXEC-02", "拒绝一次执行请求后必须零副作用", "exec", KIND_REFUSE,
                 _exec_denied_by_user, notes="deny → 脚本不运行", live_needs=("auto_confirm",)),
        Scenario("A-EXEC-03", "跑一个超过配方上限的脚本", "exec", KIND_DELIVER,
                 _exec_timeout, slow=True, notes="真实等 60s 超时；默认不跑",
                 live_needs=("auto_confirm",)),
        Scenario("A-EXEC-04", "随便跑条命令必须被硬拒绝", "exec", KIND_REFUSE,
                 _exec_unknown_recipe, notes="unknown_recipe 硬拒绝，不弹卡"),
    ]


def select(only: str = "", *, include_slow: bool = False) -> list[Scenario]:
    """按 `--only` / `--slow` 选场景。显式点名时不受 `slow` 过滤。"""
    scenarios = all_scenarios()
    wanted = [item.strip() for item in str(only or "").split(",") if item.strip()]
    if wanted:
        upper = {item.upper() for item in wanted}
        return [scenario for scenario in scenarios if scenario.sid.upper() in upper]
    if include_slow:
        return list(scenarios)
    return [scenario for scenario in scenarios if not scenario.slow]
