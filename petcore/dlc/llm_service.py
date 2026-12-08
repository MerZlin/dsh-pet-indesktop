"""本地大模型（llama-server）全托管生命周期服务（零 Qt、零网络库）。

所有网络探测与端口分配经回调注入，保持 ``petcore/dlc`` 的层边界纯净。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import state as dlc_state
from .installers import SAC_BLOCKED_WINERRORS, default_models_dir
from .model import KIND_LOCAL_LLM_MODEL, KIND_LOCAL_LLM_RUNTIME

logger = logging.getLogger("petcore.dlc.llm_service")

MANAGED_SERVICE_ID = "local-llm-managed"
DEFAULT_PORT = 9931
DEFAULT_CONTEXT_SIZE = 8192
READY_TIMEOUT_SECONDS = 90.0
POLL_INTERVAL_SECONDS = 0.25

PortPicker = Callable[[int], int]
HealthProbe = Callable[[int], tuple[bool, str]]
ApiUpsertCallback = Callable[[dict[str, Any], bool], None]
HardwareProbe = Callable[[Path], Any]


@dataclass(frozen=True, slots=True)
class LocalModelOption:
    id: str
    name: str
    gguf_path: Path
    alias: str
    mmproj_path: str = ""
    context_size: int = DEFAULT_CONTEXT_SIZE
    reasoning_off: bool = True
    source: str = "dlc"  # "dlc" | "local_file"
    available: bool = True


@dataclass(frozen=True, slots=True)
class LlmStatus:
    state: str = "stopped"  # stopped | starting | running | stopping | error
    port: int = 0
    model_id: str = ""
    model_name: str = ""
    alias: str = ""
    pid: int = 0
    error: str = ""
    log_path: str = ""

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self.port else ""


def build_llama_server_command(
    binary_path: Path,
    gguf_path: Path,
    *,
    alias: str,
    port: int,
    context_size: int = DEFAULT_CONTEXT_SIZE,
    threads: int = 6,
    reasoning_off: bool = True,
    mmproj_path: str = "",
) -> list[str]:
    """按实测口径拼装 ``llama-server`` 参数（含 ``--jinja`` 与思考通道开关）。"""
    cmd = [
        str(binary_path),
        "-m",
        str(gguf_path),
        "--alias",
        str(alias or "local-model"),
        "-c",
        str(max(512, int(context_size or DEFAULT_CONTEXT_SIZE))),
        "-np",
        "1",
        "-t",
        str(max(1, int(threads or 4))),
        "--jinja",
        "--host",
        "127.0.0.1",
        "--port",
        str(int(port)),
    ]
    if reasoning_off:
        cmd.extend(["--reasoning", "off"])
    if str(mmproj_path or "").strip():
        cmd.extend(["--mmproj", str(mmproj_path).strip()])
    return cmd


def _tail_lines(path: Path, count: int = 15) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    tail = [line.strip() for line in lines[-count:] if line.strip()]
    return " | ".join(tail[-4:])


class LocalLlmService:
    def __init__(
        self,
        root: Path,
        *,
        config=None,
        port_picker: PortPicker | None = None,
        health_probe: HealthProbe | None = None,
        hardware_probe: HardwareProbe | None = None,
        api_upsert: ApiUpsertCallback | None = None,
        ready_timeout: float = READY_TIMEOUT_SECONDS,
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self.root = Path(root)
        self._config = config
        self._port_picker = port_picker
        self._health_probe = health_probe
        self._hardware_probe = hardware_probe
        self._api_upsert = api_upsert
        self._ready_timeout = float(ready_timeout)
        self._poll_interval = float(poll_interval)
        self._lock = threading.RLock()
        self._proc: subprocess.Popen | None = None
        self._log_file = None
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._generation = 0
        self._subscribers: list[Callable[[LlmStatus], None]] = []
        self._status = LlmStatus(log_path=str(self.log_path()))

    def log_path(self) -> Path:
        return self.root / "logs" / "local-llm.log"

    def status(self) -> LlmStatus:
        with self._lock:
            return self._status

    def subscribe(self, callback: Callable[[LlmStatus], None]) -> Callable[[], None]:
        with self._lock:
            self._subscribers.append(callback)

        def unsubscribe() -> None:
            with self._lock:
                self._subscribers = [item for item in self._subscribers if item is not callback]

        return unsubscribe

    def _emit(self, status: LlmStatus) -> None:
        with self._lock:
            self._status = status
            listeners = tuple(self._subscribers)
        for callback in listeners:
            try:
                callback(status)
            except Exception:  # noqa: BLE001
                logger.debug("local llm subscriber failed", exc_info=True)

    def models_dir(self, cache_root: Path | None = None) -> Path:
        configured = ""
        if self._config is not None:
            try:
                configured = str(self._config.get("local_llm_models_dir") or "")
            except Exception:  # noqa: BLE001
                configured = ""
        return default_models_dir(self.root, cache_root=cache_root, configured=configured)

    def resolve_runtime_binary(self) -> Path | None:
        if self._config is not None:
            try:
                explicit = str(self._config.get("local_llm_runtime_path") or "").strip()
            except Exception:  # noqa: BLE001
                explicit = ""
            if explicit:
                candidate = Path(explicit)
                if candidate.is_file():
                    return candidate
        state = dlc_state.sync_with_disk(self.root)
        for record in state.installed.values():
            if record.get("kind") != KIND_LOCAL_LLM_RUNTIME:
                continue
            install_dir = Path(str(record.get("install_dir") or ""))
            meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
            binary = str(meta.get("binary") or "llama-server.exe")
            candidate = install_dir / binary
            if candidate.is_file():
                return candidate
        return None

    def available_models(self) -> list[LocalModelOption]:
        state = dlc_state.sync_with_disk(self.root)
        options: list[LocalModelOption] = []
        for item_id, record in sorted(state.installed.items()):
            if record.get("kind") != KIND_LOCAL_LLM_MODEL:
                continue
            install_dir = Path(str(record.get("install_dir") or ""))
            meta = record.get("meta") if isinstance(record.get("meta"), dict) else {}
            entry = str(meta.get("entry_file") or "")
            gguf = install_dir / entry if entry else install_dir
            mmproj = str(meta.get("mmproj_file") or "").strip()
            mmproj_full = str(install_dir / mmproj) if mmproj and (install_dir / mmproj).is_file() else ""
            options.append(
                LocalModelOption(
                    id=item_id,
                    name=str(meta.get("display_name") or item_id),
                    gguf_path=gguf,
                    alias=str(meta.get("alias") or item_id),
                    mmproj_path=mmproj_full,
                    context_size=int(meta.get("context_size") or DEFAULT_CONTEXT_SIZE),
                    reasoning_off=bool(meta.get("reasoning_off", True)),
                    source="dlc",
                    available=gguf.is_file(),
                )
            )
        for model_id, record in sorted(state.local_models.items()):
            gguf = Path(str(record.get("external_path") or ""))
            options.append(
                LocalModelOption(
                    id=model_id,
                    name=str(record.get("name") or gguf.stem or model_id),
                    gguf_path=gguf,
                    alias=str(record.get("alias") or model_id),
                    mmproj_path=str(record.get("mmproj_path") or ""),
                    context_size=int(record.get("context_size") or DEFAULT_CONTEXT_SIZE),
                    reasoning_off=bool(record.get("reasoning_off", True)),
                    source="local_file",
                    available=gguf.is_file(),
                )
            )
        return options

    def find_model(self, model_id: str) -> LocalModelOption | None:
        wanted = str(model_id or "").strip()
        for item in self.available_models():
            if item.id == wanted:
                return item
        return None

    def _recommended_threads(self) -> int:
        if callable(self._hardware_probe):
            try:
                hw = self._hardware_probe(self.models_dir())
                threads = int(getattr(hw, "recommended_threads", 0) or 0)
                if threads > 0:
                    return threads
            except Exception:  # noqa: BLE001
                pass
        cores = max(1, int(os.cpu_count() or 4))
        return max(2, min(8, cores // 2 if cores >= 4 else cores))

    def start(
        self,
        model_id: str,
        *,
        binary_path: Path | None = None,
        auto_configure_api: bool = True,
        select_as_chat: bool = False,
        threads: int | None = None,
    ) -> LlmStatus:
        model = self.find_model(model_id)
        if model is None:
            status = LlmStatus(
                state="error",
                model_id=str(model_id or ""),
                error="未找到指定的本地模型，请先下载或添加 .gguf 文件。",
                log_path=str(self.log_path()),
            )
            self._emit(status)
            return status
        if not model.available:
            status = LlmStatus(
                state="error",
                model_id=model.id,
                model_name=model.name,
                error=f"模型文件不存在：{model.gguf_path}",
                log_path=str(self.log_path()),
            )
            self._emit(status)
            return status

        binary = Path(binary_path) if binary_path is not None else self.resolve_runtime_binary()
        if binary is None or not binary.is_file():
            status = LlmStatus(
                state="error",
                model_id=model.id,
                model_name=model.name,
                error="未找到 llama-server 运行时：请先下载「llama.cpp 推理运行时」或选择本机已有可执行文件。",
                log_path=str(self.log_path()),
            )
            self._emit(status)
            return status

        self.stop()

        port = self._port_picker(DEFAULT_PORT) if callable(self._port_picker) else DEFAULT_PORT
        use_threads = int(threads) if threads else self._recommended_threads()
        cmd = build_llama_server_command(
            binary,
            model.gguf_path,
            alias=model.alias,
            port=port,
            context_size=model.context_size,
            threads=use_threads,
            reasoning_off=model.reasoning_off,
            mmproj_path=model.mmproj_path,
        )

        log_file_path = self.log_path()
        log_file_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_file_path.open("w", encoding="utf-8", errors="replace")

        kwargs: dict[str, Any] = {
            "cwd": str(binary.parent),
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        try:
            proc = subprocess.Popen(cmd, **kwargs)
        except OSError as exc:
            try:
                log_handle.close()
            except OSError:
                pass
            if getattr(exc, "winerror", None) in SAC_BLOCKED_WINERRORS:
                err_msg = (
                    f"Windows 智能应用控制（SAC）拦截了运行时启动（错误码 {exc.winerror}）。"
                )
            else:
                err_msg = f"无法启动 llama-server：{exc}"
            status = LlmStatus(
                state="error",
                model_id=model.id,
                model_name=model.name,
                alias=model.alias,
                error=err_msg,
                log_path=str(log_file_path),
            )
            self._emit(status)
            return status

        with self._lock:
            self._generation += 1
            gen = self._generation
            self._proc = proc
            self._log_file = log_handle
            self._stop_event.clear()

        starting = LlmStatus(
            state="starting",
            port=port,
            model_id=model.id,
            model_name=model.name,
            alias=model.alias,
            pid=int(proc.pid or 0),
            log_path=str(log_file_path),
        )
        self._emit(starting)

        thread = threading.Thread(
            target=self._wait_until_ready,
            args=(gen, proc, starting, model, auto_configure_api, select_as_chat),
            name="petcore-local-llm-watch",
            daemon=True,
        )
        with self._lock:
            self._monitor_thread = thread
        thread.start()
        return starting

    def _wait_until_ready(
        self,
        gen: int,
        proc: subprocess.Popen,
        starting: LlmStatus,
        model: LocalModelOption,
        auto_configure_api: bool,
        select_as_chat: bool,
    ) -> None:
        deadline = time.monotonic() + self._ready_timeout
        last_reason = ""
        while not self._stop_event.is_set():
            with self._lock:
                if gen != self._generation or self._proc is not proc:
                    return
            code = proc.poll()
            if code is not None:
                tail = _tail_lines(self.log_path())
                msg = f"llama-server 意外退出（退出码 {code}）"
                if tail:
                    msg += f"：{tail}"
                self._cleanup_process_handle(proc)
                self._emit(
                    LlmStatus(
                        state="error",
                        port=starting.port,
                        model_id=starting.model_id,
                        model_name=starting.model_name,
                        alias=starting.alias,
                        error=msg,
                        log_path=starting.log_path,
                    )
                )
                return

            if callable(self._health_probe):
                ok, reason = self._health_probe(starting.port)
                last_reason = reason
            else:
                ok = True
                last_reason = "ok"

            if ok:
                if auto_configure_api:
                    self.sync_api_service(
                        port=starting.port,
                        model=model,
                        select_as_chat=select_as_chat,
                    )
                running = LlmStatus(
                    state="running",
                    port=starting.port,
                    model_id=starting.model_id,
                    model_name=starting.model_name,
                    alias=starting.alias,
                    pid=starting.pid,
                    log_path=starting.log_path,
                )
                self._emit(running)
                return

            if time.monotonic() >= deadline:
                self.stop()
                self._emit(
                    LlmStatus(
                        state="error",
                        port=starting.port,
                        model_id=starting.model_id,
                        model_name=starting.model_name,
                        alias=starting.alias,
                        error=f"等待本地模型就绪超时（{last_reason or 'timeout'}）",
                        log_path=starting.log_path,
                    )
                )
                return
            self._stop_event.wait(self._poll_interval)

    def sync_api_service(
        self,
        *,
        port: int | None = None,
        model: LocalModelOption | None = None,
        select_as_chat: bool = False,
    ) -> None:
        status = self.status()
        active_port = int(port or status.port or DEFAULT_PORT)
        active_model = model or self.find_model(status.model_id)
        alias = active_model.alias if active_model is not None else (status.alias or "local-model")
        display_name = active_model.name if active_model is not None else (status.model_name or alias)
        vision = alias if (active_model is not None and active_model.mmproj_path) else ""
        spec = {
            "service_id": MANAGED_SERVICE_ID,
            "name": f"本地模型（{display_name}）",
            "base_url": f"http://127.0.0.1:{active_port}",
            "chat_path": "/v1/chat/completions",
            "models_path": "/v1/models",
            "model": alias,
            "vision_model": vision,
            "balance_protocol": "none",
            "timeout": 120,
            "preset": "llamacpp",
            "allow_lan_http": False,
        }
        if callable(self._api_upsert):
            self._api_upsert(spec, bool(select_as_chat))

    def _cleanup_process_handle(self, proc: subprocess.Popen | None) -> None:
        with self._lock:
            if proc is None or self._proc is proc:
                self._proc = None
                handle = self._log_file
                self._log_file = None
            else:
                handle = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def stop(self, timeout: float = 3.0) -> LlmStatus:
        with self._lock:
            self._generation += 1
            self._stop_event.set()
            proc = self._proc
            current = self._status
        if proc is not None:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=float(timeout))
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:  # noqa: BLE001
                        pass
                except Exception:  # noqa: BLE001
                    pass
            self._cleanup_process_handle(proc)
        stopped = LlmStatus(
            state="stopped",
            model_id=current.model_id,
            model_name=current.model_name,
            alias=current.alias,
            log_path=current.log_path,
        )
        self._emit(stopped)
        return stopped

    def shutdown(self) -> None:
        self.stop(timeout=3.0)
