"""本地大模型服务端回环探测（唯一端口/HTTP 出口，零 Qt）。"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

DEFAULT_PORT = 9931


def pick_free_port(preferred: int = DEFAULT_PORT) -> int:
    """优先试用 ``preferred``（9931），被占用时交给系统分配空闲回环端口。"""
    for candidate in (int(preferred), 0):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.bind(("127.0.0.1", candidate))
                return int(sock.getsockname()[1])
        except OSError:
            continue
    return int(preferred)


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_health(port: int, *, timeout: float = 1.5) -> tuple[bool, str]:
    """直连 ``http://127.0.0.1:<port>/health``；绝不走系统代理。"""
    url = f"http://127.0.0.1:{int(port)}/health"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with _direct_opener().open(req, timeout=float(timeout)) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read(8192).decode("utf-8", errors="replace")
            if status == 200:
                return True, body or "ok"
            return False, f"HTTP {status}"
    except urllib.error.HTTPError as exc:
        if int(getattr(exc, "code", 0) or 0) == 503:
            return False, "loading"
        return False, f"HTTP {int(getattr(exc, 'code', 0) or 0)}"
    except Exception as exc:  # noqa: BLE001
        return False, type(exc).__name__


def list_loaded_models(port: int, *, timeout: float = 2.0) -> tuple[str, ...]:
    """直连 ``GET http://127.0.0.1:<port>/v1/models``，返回已加载模型 id 列表。"""
    url = f"http://127.0.0.1:{int(port)}/v1/models"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with _direct_opener().open(req, timeout=float(timeout)) as resp:
            if int(getattr(resp, "status", 200) or 200) != 200:
                return ()
            payload = json.loads(resp.read(256 * 1024).decode("utf-8", errors="replace"))
    except Exception:  # noqa: BLE001
        return ()
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return ()
    return tuple(
        str(item["id"])
        for item in data
        if isinstance(item, dict) and str(item.get("id") or "").strip()
    )
