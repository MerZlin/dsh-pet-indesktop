"""Node 系子进程恒以 UTF-8 输出：中文 Windows(GBK) 下不得按 locale 解码（issue #410）。

用真实子进程写 UTF-8 字节，只把「系统 locale 编码」这一操作系统边界换成 GBK。
"""
from __future__ import annotations

import subprocess
import sys

import pytest

from pet import agent_link, harness_launcher

# 「安」的 UTF-8 字节按 GBK 解码会失败，即 issue 里的 UnicodeDecodeError。
TEXT = "→ 依赖安装完成 --no-open"
EMIT = [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({TEXT!r}.encode('utf-8'))"]


@pytest.fixture(autouse=True)
def gbk_locale(monkeypatch):
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "gbk")


def test_pnpm_output_is_decoded_as_utf8(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_link, "_pnpm_command", lambda: list(EMIT))
    assert agent_link._run_pnpm(tmp_path, "install") == (0, TEXT)


def test_pnpm_bootstrap_install_output_does_not_break_the_reader(monkeypatch, tmp_path):
    script = tmp_path / "npm_cli.py"
    script.write_text(
        f"import sys; sys.stdout.buffer.write({TEXT!r}.encode('utf-8'))", encoding="utf-8",
    )
    found = iter([None, "pnpm-cli"])
    monkeypatch.setattr(agent_link, "_find_pnpm_cli", lambda: next(found))
    monkeypatch.setattr(agent_link, "_which", lambda name: sys.executable)
    monkeypatch.setattr(agent_link, "_npm_cli", lambda: str(script))
    seen = []
    real_run = subprocess.run

    def run(*args, **kwargs):
        seen.append(real_run(*args, **kwargs))
        return seen[-1]

    monkeypatch.setattr(subprocess, "run", run)
    assert agent_link._pnpm_cli() == "pnpm-cli"
    assert seen[0].stdout == TEXT


def test_dsh_version_is_decoded_as_utf8():
    assert harness_launcher._dsh_version(list(EMIT)) == TEXT


def test_no_open_probe_reads_utf8_help():
    assert harness_launcher._probe_no_open(list(EMIT)) == (True, True)


def test_npm_global_root_is_decoded_as_utf8(monkeypatch, tmp_path):
    root = tmp_path / "安装目录"
    root.mkdir()
    real_run = subprocess.run

    def run(command, **kwargs):
        emit = f"import sys; sys.stdout.buffer.write({str(root)!r}.encode('utf-8'))"
        return real_run([sys.executable, "-c", emit], **kwargs)

    monkeypatch.setattr(harness_launcher, "_which", lambda name: "npm" if name == "npm" else None)
    monkeypatch.setattr(subprocess, "run", run)
    assert root in harness_launcher._npm_global_roots()
