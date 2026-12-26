"""Close the streams and reap an owned stdio child, published or not."""
from __future__ import annotations

import subprocess
from contextlib import suppress
from threading import Thread
from typing import Callable


def close_stdio_stream(proc: subprocess.Popen | None, name: str) -> None:
    stream = getattr(proc, name, None)
    if stream is not None and not stream.closed:
        with suppress(OSError):
            stream.close()


def reap_stdio_child(
    proc: subprocess.Popen,
    *,
    close_stream: Callable[[str], None],
    terminate_first: bool,
    stderr_thread: Thread | None = None,
) -> None:
    try:
        close_stream("stdin")
        # An unpublished child cannot serve the connection. A leased writer
        # may be blocked on its peer and needs termination to release its lease.
        if terminate_first and proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
    finally:
        for name in ("stdout", "stderr"):
            close_stream(name)
        if stderr_thread is not None:
            stderr_thread.join(timeout=2)
