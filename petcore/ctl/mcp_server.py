"""``petcore mcp``：基于 ``petcore/ctl/surface.py`` 自动映射的薄封装 stdio MCP Server。

设计边界（硬红线）：
- 严格零 Qt、零网络库、零常驻监听端口、零后台线程；仅通过标准输入/输出
  （newline-delimited JSON-RPC 2.0）与宿主 MCP 客户端通信。
- 零重复业务逻辑：全部工具定义自动从 ``surface.domain_specs()`` 派生，工具调用在进程内
  直接复用既有 ``petcore.ctl.*`` / ``settings_cli`` / ``mods.cli`` / ``autostart`` 处理器，
  完整继承目录锁、干跑、密钥拒绝、系统菜单保护与只读红线。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, TextIO

from .. import __version__, paths
from ..settings_schema import as_dicts as settings_schema_dicts
from . import common, surface

SERVER_NAME = "petcore-mcp"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

#: 这些 CLI 选项接收显式 "true"/"false" 字符串值，而非 argparse store_true 开关。
_VALUE_BOOL_FLAGS = frozenset({"hidden", "enabled", "archived", "pinned"})

#: 接受 --mods-dir 的控制面域（settings 与 autostart 解析器不接受 --mods-dir）。
_MODS_DIR_DOMAINS = frozenset(
    {
        "ai",
        "catalog",
        "anim-groups",
        "menu",
        "persona",
        "todo",
        "memory",
        "meme",
        "api-service",
        "pets",
        "mods",
    }
)


def _action_from_command(domain: str, command_name: str) -> str:
    prefix = f"petcore {domain} "
    text = str(command_name or "").strip()
    if text.startswith(prefix):
        return text[len(prefix) :].strip()
    parts = text.split()
    return parts[-1] if parts else ""


def _tool_name(domain: str) -> str:
    return f"petcore_{domain.replace('-', '_')}"


def _build_domain_index(*, read_only: bool = False) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for spec in surface.domain_specs():
        domain = str(spec.get("domain") or "").strip()
        if not domain or domain == "mcp":
            continue
        commands: dict[str, dict[str, Any]] = {}
        for cmd in spec.get("commands") or ():
            if not isinstance(cmd, dict):
                continue
            action = _action_from_command(domain, str(cmd.get("name") or ""))
            if not action:
                continue
            mutates = bool(cmd.get("mutates", False))
            if read_only and mutates:
                continue
            commands[action] = {
                "name": str(cmd.get("name") or ""),
                "args": str(cmd.get("args") or ""),
                "mutates": mutates,
            }
        if not commands:
            continue
        index[_tool_name(domain)] = {
            "domain": domain,
            "summary": str(spec.get("summary") or ""),
            "storage": str(spec.get("storage") or ""),
            "commands": commands,
        }
    return index


def build_tool_definitions(*, read_only: bool = False) -> list[dict[str, Any]]:
    """从 ``surface.domain_specs()`` 自动生成全部 MCP Tool 定义。"""
    tools: list[dict[str, Any]] = []
    for tool_name, entry in _build_domain_index(read_only=read_only).items():
        domain = entry["domain"]
        commands: dict[str, dict[str, Any]] = entry["commands"]
        actions = list(commands.keys())
        lines = [entry["summary"]]
        if entry["storage"]:
            lines.append(f"存储：{entry['storage']}")
        lines.append("可用 action：")
        for action, meta in commands.items():
            tag = "写操作" if meta["mutates"] else "只读"
            sig = f"{action} {meta['args']}".strip()
            lines.append(f"- {sig}（{tag}）")

        any_mutates = any(meta["mutates"] for meta in commands.values())
        tools.append(
            {
                "name": tool_name,
                "description": "\n".join(lines),
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": actions,
                            "description": f"petcore {domain} 子命令名",
                        },
                        "positionals": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "按命令签名顺序传入的位置参数列表",
                        },
                        "flags": {
                            "type": "object",
                            "description": (
                                "命名选项字典（键可省略前缀 --，下划线自动转连字符，"
                                "例如 {'label': '干饭', 'items': ['吃泡面'], 'dry_run': true}）"
                            ),
                            "additionalProperties": True,
                        },
                        "args": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "可选：原始 CLI 参数数组（直接附加在子命令后）",
                        },
                        "payload": {
                            "description": (
                                "可选：复杂 JSON 对象/数组或长文本；自动写入临时 UTF-8 文件并绑定到 "
                                "--file / --value-file / --prompt-file / --text-file"
                            ),
                        },
                        "character": {
                            "type": "string",
                            "description": "可选快捷参数：等同 --character <id>",
                        },
                        "slot": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 128,
                            "description": "可选快捷参数：等同 --slot <N>",
                        },
                        "dry_run": {
                            "type": "boolean",
                            "description": "可选快捷参数：等同 --dry-run（只校验与预览，不写盘）",
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
                "annotations": {
                    "title": f"petcore {domain}",
                    "readOnlyHint": not any_mutates,
                    "destructiveHint": any_mutates,
                    "openWorldHint": False,
                },
            }
        )
    return tools


def build_resource_definitions() -> list[dict[str, Any]]:
    return [
        {
            "uri": "petcore://ai/surface",
            "name": "petcore AI Control Surface",
            "description": "petcore 全部公开控制面域、命令、路径、热重载策略与只读红线",
            "mimeType": "application/json",
        },
        {
            "uri": "petcore://ai/paths",
            "name": "petcore Data Paths",
            "description": "当前实例的数据目录与全部关键配置文件路径",
            "mimeType": "application/json",
        },
        {
            "uri": "petcore://ai/status",
            "name": "petcore Runtime Status Summary",
            "description": "活跃桌宠、角色、菜单、素材分组、人格、待办、记忆、表情包与 API 状态摘要",
            "mimeType": "application/json",
        },
        {
            "uri": "petcore://settings/schema",
            "name": "petcore Settings Schema",
            "description": "全部 config.json / config-pet-N.json 设置项的机器可读 Schema",
            "mimeType": "application/json",
        },
    ]


def _resolve_handler(domain: str) -> Callable[[list[str]], int] | None:
    if domain == "ai":
        return surface.main
    if domain == "catalog":
        from . import catalog_cli

        return catalog_cli.main
    if domain == "anim-groups":
        from . import anim_groups_cli

        return anim_groups_cli.main
    if domain == "menu":
        from . import menu_cli

        return menu_cli.main
    if domain == "persona":
        from . import persona_cli

        return persona_cli.main
    if domain == "todo":
        from . import todo_cli

        return todo_cli.main
    if domain == "memory":
        from . import memory_cli

        return memory_cli.main
    if domain == "meme":
        from . import meme_cli

        return meme_cli.main
    if domain == "api-service":
        from . import api_service_cli

        return api_service_cli.main
    if domain == "pets":
        from . import pets_cli

        return pets_cli.main
    if domain == "settings":
        from .. import settings_cli

        return settings_cli.main
    if domain == "mods":
        from ..mods import cli as mods_cli

        return mods_cli.main
    return None


def _run_autostart(action: str, root: Path, instance: str | None = None) -> tuple[int, dict[str, Any]]:
    from ..platform import autostart

    autostart.configure(
        root=root,
        instance=instance,
        working_directory=paths.repo_root(),
    )
    if action == "status":
        return 0, {"ok": True, "action": "status", "enabled": bool(autostart.is_enabled())}
    if action == "on":
        ok = bool(autostart.enable())
        return (0 if ok else 1), {"ok": ok, "action": "on", "enabled": bool(autostart.is_enabled())}
    if action == "off":
        ok = bool(autostart.disable())
        return (0 if ok else 1), {"ok": ok, "action": "off", "enabled": bool(autostart.is_enabled())}
    return 2, {"ok": False, "error": f"不支持的 autostart action：{action}"}


def _flag_tokens(key: str, value: Any) -> list[str]:
    norm = str(key or "").strip().lstrip("-").replace("_", "-")
    if not norm or value is None:
        return []
    if norm in _VALUE_BOOL_FLAGS and isinstance(value, bool):
        return [f"--{norm}", "true" if value else "false"]
    if isinstance(value, bool):
        return [f"--{norm}"] if value else []
    if isinstance(value, (dict, list)):
        return [f"--{norm}", json.dumps(value, ensure_ascii=False)]
    return [f"--{norm}", str(value)]


def _payload_flag_and_text(domain: str, action: str, payload: Any) -> tuple[str, str]:
    if domain == "settings" and action == "set":
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False, indent=2)
        return "--value-file", text
    if domain == "persona" and action in {"create", "update"} and isinstance(payload, str):
        return "--prompt-file", payload
    if domain == "memory" and action in {"add", "update"} and isinstance(payload, str):
        return "--text-file", payload
    if isinstance(payload, str):
        return "--file", payload
    return "--file", json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _invoke_cli_in_process(handler: Callable[[list[str]], int], argv: list[str]) -> tuple[int, str, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    exit_code = 0
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        try:
            exit_code = int(handler(argv) or 0)
        except SystemExit as exc:
            code = exc.code
            if code is None:
                exit_code = 0
            elif isinstance(code, int):
                exit_code = code
            else:
                err_buf.write(str(code))
                exit_code = 1
        except Exception as exc:  # noqa: BLE001 - 单次工具异常不能击穿 MCP 主循环
            err_buf.write(f"{type(exc).__name__}: {exc}")
            exit_code = 1
    return exit_code, out_buf.getvalue().strip(), err_buf.getvalue().strip()


class PetcoreMcpServer:
    """薄封装 stdio MCP Server：直接复用 petcore 控制面注册表与 CLI 处理器。"""

    def __init__(
        self,
        *,
        root: Path,
        mods_dirs: tuple[Path, ...] = (),
        instance: str | None = None,
        read_only: bool = False,
    ) -> None:
        self.root = Path(root)
        self.mods_dirs = tuple(Path(p) for p in mods_dirs)
        self.instance = instance
        self.read_only = bool(read_only)
        self._full_index = _build_domain_index(read_only=False)
        self._active_index = _build_domain_index(read_only=self.read_only)

    # ---------------------------------------------------------------- MCP 方法
    def handle_message(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict):
            return self._error(None, -32600, "Invalid Request: expected JSON object")
        msg_id = message.get("id")
        method = message.get("method")
        params = message.get("params")
        is_notification = "id" not in message

        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return self._error(msg_id, -32600, "Invalid Request: missing method")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self._error(msg_id, -32602, "Invalid params: expected JSON object")

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or "").strip()
            protocol = (
                client_proto
                if client_proto in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            return self._result(
                msg_id,
                {
                    "protocolVersion": protocol,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": SERVER_NAME,
                        "version": __version__,
                    },
                    "instructions": (
                        "这是 DSH 桌宠（petcore）的本地控制面 MCP 服务。"
                        "建议先读取 petcore://ai/surface 或调用 petcore_ai(action='surface') 了解全部域与安全边界；"
                        "写入前优先传 dry_run=true 预览；严禁传入 API Key/Cookie/Token。"
                    ),
                },
            )

        if method == "ping":
            return self._result(msg_id, {})

        if method == "tools/list":
            return self._result(
                msg_id, {"tools": build_tool_definitions(read_only=self.read_only)}
            )

        if method == "tools/call":
            return self._handle_tool_call(msg_id, params)

        if method == "resources/list":
            return self._result(msg_id, {"resources": build_resource_definitions()})

        if method == "resources/read":
            return self._handle_resource_read(msg_id, params)

        if is_notification:
            return None
        return self._error(msg_id, -32601, f"Method not found: {method}")

    def _handle_tool_call(self, msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        tool_name = str(params.get("name") or "").strip()
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return self._error(msg_id, -32602, "Invalid params: arguments must be an object")

        full_entry = self._full_index.get(tool_name)
        if full_entry is None:
            return self._tool_error(msg_id, f"未知工具：{tool_name}")

        action = str(arguments.get("action") or "").strip()
        if not action:
            return self._tool_error(msg_id, "缺少必填参数 action")

        cmd_meta = full_entry["commands"].get(action)
        if cmd_meta is None:
            allowed = ", ".join(full_entry["commands"].keys())
            return self._tool_error(
                msg_id, f"工具 {tool_name} 不支持 action={action!r}（可选：{allowed}）"
            )

        if self.read_only and cmd_meta["mutates"]:
            return self._tool_error(
                msg_id,
                f"当前 MCP 服务处于只读模式（--read-only），已拒绝写入操作：{tool_name}.{action}",
            )

        domain = str(full_entry["domain"])
        if domain == "autostart":
            code, payload = _run_autostart(action, self.root, instance=self.instance)
            return self._tool_payload(msg_id, payload, is_error=code != 0)

        handler = _resolve_handler(domain)
        if handler is None:
            return self._tool_error(msg_id, f"未绑定处理器：{domain}")

        with tempfile.TemporaryDirectory(prefix="petcore-mcp-") as tmp_dir:
            try:
                argv = self._build_argv(domain, action, arguments, Path(tmp_dir))
            except ValueError as exc:
                return self._tool_error(msg_id, str(exc))
            code, stdout_text, stderr_text = _invoke_cli_in_process(handler, argv)

        return self._format_cli_result(msg_id, code, stdout_text, stderr_text)

    def _build_argv(
        self,
        domain: str,
        action: str,
        arguments: dict[str, Any],
        tmp_dir: Path,
    ) -> list[str]:
        argv: list[str] = [action]

        positionals = arguments.get("positionals")
        if positionals is not None:
            if not isinstance(positionals, list):
                raise ValueError("positionals 必须是字符串数组")
            argv.extend(str(item) for item in positionals)

        raw_flags = arguments.get("flags")
        seen_flags: set[str] = set()
        if raw_flags is not None:
            if not isinstance(raw_flags, dict):
                raise ValueError("flags 必须是对象")
            for key, val in raw_flags.items():
                norm = str(key or "").strip().lstrip("-").replace("_", "-")
                if not norm:
                    continue
                if norm in {"root", "out"}:
                    raise ValueError(f"MCP 模式下不允许覆盖 --{norm}，请使用服务端配置的数据目录")
                seen_flags.add(norm)
                argv.extend(_flag_tokens(norm, val))

        raw_args = arguments.get("args")
        if raw_args is not None:
            if not isinstance(raw_args, list):
                raise ValueError("args 必须是字符串数组")
            for token in raw_args:
                text = str(token)
                if text in {"--root", "--out"} or text.startswith("--root=") or text.startswith("--out="):
                    raise ValueError("MCP 模式下不允许在 args 中覆盖 --root 或 --out")
                if text.startswith("--"):
                    seen_flags.add(text.lstrip("-").split("=", 1)[0])
                argv.append(text)

        if "character" in arguments and arguments["character"] is not None:
            if "character" not in seen_flags:
                argv.extend(["--character", str(arguments["character"])])
                seen_flags.add("character")

        if "slot" in arguments and arguments["slot"] is not None:
            if "slot" not in seen_flags:
                argv.extend(["--slot", str(int(arguments["slot"]))])
                seen_flags.add("slot")

        if arguments.get("dry_run") is True and "dry-run" not in seen_flags:
            argv.append("--dry-run")
            seen_flags.add("dry-run")

        if "payload" in arguments and arguments["payload"] is not None:
            flag_name, text = _payload_flag_and_text(domain, action, arguments["payload"])
            flag_key = flag_name.lstrip("-")
            if flag_key not in seen_flags:
                tmp_file = tmp_dir / "payload.json"
                tmp_file.write_text(text, encoding="utf-8")
                argv.extend([flag_name, str(tmp_file)])
                seen_flags.add(flag_key)

        if domain == "settings" and action == "list" and "json" not in seen_flags:
            argv.append("--json")

        # 统一注入服务端锁定的 --root（和可选 --mods-dir）。
        if domain == "mods":
            # mods cli 在顶层解析 --root / --mods-dir（位于子命令前）
            prefix: list[str] = ["--root", str(self.root)]
            for mdir in self.mods_dirs:
                prefix.extend(["--mods-dir", str(mdir)])
            return prefix + argv

        argv.extend(["--root", str(self.root)])
        if domain in _MODS_DIR_DOMAINS:
            for mdir in self.mods_dirs:
                argv.extend(["--mods-dir", str(mdir)])
        return argv

    def _format_cli_result(
        self,
        msg_id: Any,
        exit_code: int,
        stdout_text: str,
        stderr_text: str,
    ) -> dict[str, Any]:
        parsed: Any = None
        if stdout_text:
            try:
                parsed = json.loads(stdout_text)
            except ValueError:
                parsed = None
        if isinstance(parsed, dict):
            is_error = exit_code != 0 or parsed.get("ok") is False
            return self._tool_payload(msg_id, parsed, is_error=is_error)
        if parsed is not None:
            payload = {"ok": exit_code == 0, "data": parsed}
            return self._tool_payload(msg_id, payload, is_error=exit_code != 0)
        payload = {
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "output": stdout_text,
        }
        if stderr_text:
            payload["stderr"] = stderr_text
        return self._tool_payload(msg_id, payload, is_error=exit_code != 0)

    def _handle_resource_read(self, msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        uri = str(params.get("uri") or "").strip()
        if uri == "petcore://ai/surface":
            data = surface.build_surface_payload(self.root)
        elif uri == "petcore://ai/paths":
            data = {"ok": True, "paths": surface.data_paths_payload(self.root)}
        elif uri == "petcore://ai/status":
            argv = ["status", "--root", str(self.root)]
            for mdir in self.mods_dirs:
                argv.extend(["--mods-dir", str(mdir)])
            code, out_text, err_text = _invoke_cli_in_process(surface.main, argv)
            if code != 0:
                return self._error(msg_id, -32603, f"读取状态失败：{err_text or out_text}")
            data = json.loads(out_text)
        elif uri == "petcore://settings/schema":
            items = settings_schema_dicts()
            data = {"schema": 1, "count": len(items), "settings": items}
        else:
            return self._error(msg_id, -32602, f"未知资源 URI：{uri}")

        return self._result(
            msg_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(data, ensure_ascii=False, indent=2),
                    }
                ]
            },
        )

    @staticmethod
    def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    @staticmethod
    def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": int(code), "message": str(message)},
        }

    def _tool_payload(
        self, msg_id: Any, payload: dict[str, Any], *, is_error: bool
    ) -> dict[str, Any]:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        return self._result(
            msg_id,
            {
                "content": [{"type": "text", "text": text}],
                "structuredContent": payload,
                "isError": bool(is_error),
            },
        )

    def _tool_error(self, msg_id: Any, message: str) -> dict[str, Any]:
        return self._tool_payload(msg_id, {"ok": False, "error": message}, is_error=True)

    # ---------------------------------------------------------------- Stdio 主循环
    def serve_streams(self, in_stream: TextIO, out_stream: TextIO) -> int:
        for raw_line in in_stream:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:
                resp = self._error(None, -32700, f"Parse error: {exc}")
            else:
                resp = self.handle_message(msg)
            if resp is not None:
                out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
                out_stream.flush()
        return 0


def build_client_config_snippet(
    *,
    root: Path,
    read_only: bool = False,
) -> dict[str, Any]:
    """生成可直接粘贴进 Claude Desktop / Cursor / Antigravity 的 MCP 配置示例。"""
    is_frozen = bool(getattr(sys, "frozen", False))
    args = (
        ["mcp", "--root", str(root)]
        if is_frozen
        else ["-m", "petcore", "mcp", "--root", str(root)]
    )
    if read_only:
        args.append("--read-only")
    return {
        "mcpServers": {
            "petcore": {
                "command": sys.executable,
                "args": args,
            }
        }
    }


def _parser() -> argparse.ArgumentParser:
    base = common.common_parser()
    parser = argparse.ArgumentParser(
        prog="petcore mcp",
        description="启动 petcore 薄封装 stdio MCP Server（零 Qt、零端口）。",
        parents=[base],
    )
    parser.add_argument(
        "--read-only",
        action="store_true",
        help="只读模式：仅暴露查询类工具并拒绝一切写操作",
    )
    parser.add_argument(
        "--describe",
        action="store_true",
        help="输出 MCP 工具清单与客户端配置片段 JSON 后立即退出（不进入 stdio 循环）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    except SystemExit as exc:
        return int(exc.code or 0)

    root = common.resolve_root(args)
    mods_dirs = common.extra_mod_dirs(args)
    read_only = bool(getattr(args, "read_only", False))

    if getattr(args, "describe", False):
        tools = build_tool_definitions(read_only=read_only)
        resources = build_resource_definitions()
        payload = {
            "ok": True,
            "server": {"name": SERVER_NAME, "version": __version__},
            "protocol_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
            "transport": "stdio",
            "read_only": read_only,
            "data_root": str(root),
            "tool_count": len(tools),
            "tools": [
                {
                    "name": item["name"],
                    "actions": item["inputSchema"]["properties"]["action"]["enum"],
                    "read_only": item["annotations"]["readOnlyHint"],
                }
                for item in tools
            ],
            "resources": resources,
            "client_config": build_client_config_snippet(root=root, read_only=read_only),
        }
        return common.emit(payload, args)

    if sys.stdin is None or sys.stdout is None:
        return 2

    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    server = PetcoreMcpServer(
        root=root,
        mods_dirs=mods_dirs,
        instance=getattr(args, "instance", None),
        read_only=read_only,
    )
    return server.serve_streams(sys.stdin, sys.stdout)


__all__ = [
    "DEFAULT_PROTOCOL_VERSION",
    "SERVER_NAME",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "PetcoreMcpServer",
    "build_client_config_snippet",
    "build_resource_definitions",
    "build_tool_definitions",
    "main",
]
