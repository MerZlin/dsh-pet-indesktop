"""本地大模型部署前的硬件与磁盘探测（零 Qt、零网络）。"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class HardwareSnapshot:
    total_ram_gb: float
    available_ram_gb: float
    cpu_cores: int
    recommended_threads: int
    gpu_name: str
    recommended_backend: str
    disk_free_gb: float
    disk_path: str

    def summary_text(self) -> str:
        ram = (
            f"内存 {self.available_ram_gb:.1f}/{self.total_ram_gb:.1f} GB 可用"
            if self.total_ram_gb > 0
            else "内存未知"
        )
        gpu = self.gpu_name or "未检测到独立显卡（CPU 推理）"
        return (
            f"{ram} · CPU {self.cpu_cores} 核（建议 {self.recommended_threads} 线程）· "
            f"{gpu}（推荐 {self.recommended_backend}）· 目录剩余 {self.disk_free_gb:.1f} GB"
        )


def _memory_bytes() -> tuple[int, int]:
    if sys.platform == "win32":
        class _MemoryStatusEx(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        try:
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return int(status.ullTotalPhys), int(status.ullAvailPhys)
        except Exception:  # noqa: BLE001
            return 0, 0
    if sys.platform.startswith("linux"):
        try:
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                key, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts and parts[0].isdigit():
                    info[key] = int(parts[0]) * 1024
            return info.get("MemTotal", 0), info.get("MemAvailable", 0)
        except OSError:
            return 0, 0
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=2.0)
            total = int(out.strip())
            return total, total // 2
        except Exception:  # noqa: BLE001
            return 0, 0
    return 0, 0


def _gpu_hint() -> tuple[str, str]:
    if sys.platform != "win32":
        return "", "cpu"
    try:
        from . import gpu as gpu_mod

        names, _err = gpu_mod._dxgi_adapter_names()  # noqa: SLF001
        if names:
            first = next(iter(names.values()))
            lower = first.lower()
            if "nvidia" in lower:
                return first, "cuda / cpu"
            if "amd" in lower or "radeon" in lower or "intel" in lower:
                return first, "vulkan / cpu"
            return first, "cpu"
    except Exception:  # noqa: BLE001
        pass
    return "", "cpu"


def _disk_free_bytes(path: Path) -> tuple[int, str]:
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return int(usage.free), str(probe)
    except OSError:
        return 0, str(path)


def probe_hardware(models_dir: Path) -> HardwareSnapshot:
    total_ram, avail_ram = _memory_bytes()
    cores = max(1, int(os.cpu_count() or 4))
    threads = max(2, min(8, cores // 2 if cores >= 4 else cores))
    gpu_name, backend = _gpu_hint()
    free_bytes, disk_path = _disk_free_bytes(Path(models_dir))
    gib = 1024**3
    return HardwareSnapshot(
        total_ram_gb=round(total_ram / gib, 2) if total_ram else 0.0,
        available_ram_gb=round(avail_ram / gib, 2) if avail_ram else 0.0,
        cpu_cores=cores,
        recommended_threads=threads,
        gpu_name=gpu_name,
        recommended_backend=backend,
        disk_free_gb=round(free_bytes / gib, 2) if free_bytes else 0.0,
        disk_path=disk_path,
    )
