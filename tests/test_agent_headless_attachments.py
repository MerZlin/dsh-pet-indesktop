# -*- coding: utf-8 -*-
"""D4.5-C1：headless 的**附件入口**（`--attach`）——物化、账本、载荷、上路。

这一批把"产品 headless 没有附件入口"这条 blocked 补上：`--attach` 走的是**面板那条
同一份链**（`harness_attachments.stage` → `AttachmentLedger.record` →
`harness_context.build/payload_for` → Harness 提交），不是给某个格式开的新通道。

七条纪律在这里被钉住：

1. `--attach` 两种写法都认、可重复，缺值就是配置错（退出码 2 的那一类）；
2. 进程内引擎**没有**这条链 ⇒ 明确拒绝，绝不"收了参数然后什么都不做"；
3. 源文件读不到 ⇒ 一个字节的正文都不发（不是"发出去再说明"）；
4. 副本落在工作区里、字节与源一致、账本同时记**源**与**副本**两份事实；
5. 模型真能读到内容：Harness 自己的 `doc.read` 在工作区副本上读出文件里的 token；
6. 图片按**产品自己的声明**上路：声明看图 → 真 image part（字节逐字节相等）、
   没有声明 → 请求里一次都不出现图片字节，且提示里点名"未发送"；
7. 那句话只有一个出处（面板与 headless 同一句，不是各写一份）。
"""
from __future__ import annotations

import base64
import http.server
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from pet import agent_headless
from pet.assistant import harness_lane as lane_mod

from tests.test_harness_client_support import harness_binary

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR_NAME = "dsh-pet-standalone"

#: 一张人工 1×1 PNG（本测试自己写出来的字节，不是任何用户素材）。
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c63000100000500010d0a2d2b400000000049454e44ae426082"
)
DOCX_TOKEN = "C1DOCX-TESTONLY"


# --------------------------------------------------------------------- 夹具
def _docx(path: Path) -> Path:
    """一份真 .docx：正文两段，编号只在正文里。

    用测试套件既有的那只 `build_docx`（纯标准库 zipfile 造的 OOXML 包，
    `tests/test_agent_docx.py` 与两条 harness 附件 e2e 用的同一份）。**不引
    `python-docx`**：它不在 `requirements.txt` 里，测试却 import 它 ⇒ 这台机器与
    CI 上都是 `ModuleNotFoundError`（收集期就红），而 Harness 的 `doc.read` 与产品的
    `attachments.extract_docx_text` 都只读 `word/document.xml`，不需要 Word 写的包。
    """
    from tests.test_agent_docx import build_docx

    return build_docx(path, ["附件样本", f"样本编号：{DOCX_TOKEN}"])


def _script(path: Path, turns) -> Path:
    path.write_text(json.dumps({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": list(turns),
    }, ensure_ascii=False), encoding="utf-8")
    return path


def _config_dir_from_appdata(appdata: Path) -> Path:
    if sys.platform == "win32":
        return appdata / APP_DIR_NAME
    if sys.platform == "darwin":
        return appdata / "Library" / "Application Support" / APP_DIR_NAME
    return appdata / ".config" / APP_DIR_NAME


def _store(root: Path) -> Path:
    return _config_dir_from_appdata(root / "appdata") / "harness" / "store"


def _events(root: Path) -> list[dict]:
    db = _store(root) / "harness.sqlite3"
    if not db.is_file():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = []
        for sequence, category, envelope in con.execute(
            "SELECT sequence, category, envelope FROM events ORDER BY sequence"
        ):
            rows.append({"sequence": sequence, "category": category,
                         "envelope": json.loads(envelope)})
        return rows
    finally:
        con.close()


def _blob(root: Path, ref) -> bytes:
    digest = str((ref or {}).get("digest") or "")
    if not digest:
        return b""
    hexpart = digest.split(":")[-1]
    path = _store(root) / "blobs" / "sha256" / hexpart[:2] / hexpart
    return path.read_bytes() if path.is_file() else b""


def _payload_text(root: Path) -> str:
    """提交载荷里**模型读到的那段正文**（`user_intent.contentRef` 那份 blob）。"""
    for row in _events(root):
        if row["category"] != "user_intent":
            continue
        payload = row["envelope"].get("payload") or {}
        return _blob(root, payload.get("contentRef")).decode("utf-8", "replace")
    return ""


def _tool_outputs(root: Path) -> list[str]:
    return [
        _blob(root, (row["envelope"].get("payload") or {}).get("outputRef")).decode(
            "utf-8", "replace")
        for row in _events(root)
        if row["category"] == "tool_result"
    ]


def _isolated(root: Path) -> dict:
    """把子进程的四样东西全部锁进 `root`（APPDATA/工作区/store/附件树都在它下面）。"""
    appdata = root / "appdata"
    workspace = root / "workspace"
    appdata.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["APPDATA"] = str(appdata)
    env["LOCALAPPDATA"] = str(appdata)
    env["HOME"] = str(appdata)
    env["USERPROFILE"] = str(appdata)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PET_HARNESS_BIN"] = str(HARNESS_BINARY)
    for key in ("QT_QPA_PLATFORM", "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH"):
        env.pop(key, None)
    for name, path in (("APPDATA", appdata), ("workspace", workspace)):
        assert str(Path(path).resolve()).startswith(str(root.resolve())), name
    return env


def _write_config(env: dict, *, base_url: str, workspace: Path, provider: dict) -> None:
    config_dir = _config_dir_from_appdata(Path(env["APPDATA"]))
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.json").write_text(json.dumps({
        "version": 4,
        "feature_activation": {"version": 2, "enabled": ["chat", "assistant"]},
        "assistant_persona": "",
        "chat_agent_write_root": str(workspace),
        "chat": {
            "enabled": True,
            "active_provider": "fake",
            "providers": {"fake": dict(provider, base_url=base_url, chat_path="/v1/chat/completions")},
            "web_search": {"enabled": False},
        },
    }, ensure_ascii=False), encoding="utf-8")


class _Endpoint:
    """按序回放 OpenAI 兼容 SSE，并把**请求体原样**记下来（只看不猜）。"""

    def __init__(self, answer: str = "done"):
        self.answer = answer
        self.bodies: list[bytes] = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                return

            def do_POST(self):  # noqa: N802 - http.server 的接口名
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                endpoint.bodies.append(body)
                chunk = {
                    "id": "chatcmpl-c1", "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"role": "assistant",
                                                       "content": endpoint.answer},
                                 "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
                }
                raw = (b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]\n\n")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()

            def do_GET(self):  # noqa: N802 - /models 发现：本测试不需要
                raw = b'{"data": []}'
                self.send_response(404)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def image_parts(self) -> list[dict]:
        found = []
        for body in self.bodies:
            try:
                payload = json.loads(body)
            except ValueError:
                continue
            for message in payload.get("messages") or ():
                content = message.get("content")
                if isinstance(content, list):
                    found.extend(part for part in content
                                 if isinstance(part, dict) and part.get("type") == "image_url")
        return found

    def text(self) -> str:
        parts = []
        for body in self.bodies:
            try:
                payload = json.loads(body)
            except ValueError:
                continue
            for message in payload.get("messages") or ():
                content = message.get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    parts.extend(str(part.get("text") or "") for part in content
                                 if isinstance(part, dict) and part.get("type") == "text")
        return "\n".join(parts)


def _run_cli(env: dict, workspace: Path, *extra) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pet", "--agent", "这一轮附了什么？",
         "--workspace", str(workspace), "--json", "--harness",
         "--harness-approval", "allow", *extra],
        cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=240,
    )


def _lines(proc: subprocess.CompletedProcess) -> list[dict]:
    out = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# --------------------------------------------------------------- 1. 参数面
def test_attach_is_parsed_in_both_forms_and_can_repeat():
    args = agent_headless._parse_agent_args(
        ["--agent", "x", "--attach", "a.docx", "--attach=b.pdf", "--attach", "c.png"])
    assert args.attachments == ("a.docx", "b.pdf", "c.png")
    # 不给附件时是空元组（纯文字轮一个字节都不变）
    assert agent_headless._parse_agent_args(["--agent", "x"]).attachments == ()


def test_attach_without_a_value_is_a_config_error():
    with pytest.raises(agent_headless.ConfigError):
        agent_headless._parse_agent_args(["--agent", "x", "--attach"])


def test_the_in_process_engine_refuses_attachments_instead_of_dropping_them(tmp_path):
    """进程内引擎没有这条链：**明确拒绝**，不是"收下参数然后什么都不做"。"""
    source = _docx(tmp_path / "a.docx")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(agent_headless.ConfigError) as error:
        agent_headless.run_agent("x", workspace=str(workspace), harness=False,
                                 attachments=[str(source)])
    assert "--harness" in str(error.value)
    assert not (workspace / ".dsh-attachments").exists()


def test_a_missing_attachment_is_refused_before_anything_is_sent(tmp_path):
    root = tmp_path / "run"
    env = _isolated(root)
    monkey = pytest.MonkeyPatch()
    try:
        for key in ("APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE", "PET_HARNESS_BIN",
                    "PYTHONPATH"):
            monkey.setenv(key, env[key])
        with pytest.raises(agent_headless.ConfigError) as error:
            agent_headless.run_agent(
                "x", workspace=str(root / "workspace"), harness=True,
                turn_id="c1missing0001",
                attachments=[str(root / "nope.docx")])
    finally:
        monkey.undo()
    assert "nope.docx" in str(error.value)
    # 一个字节的正文都没有发出去：store 里连一个事件都没有
    assert _events(root) == []


# --------------------------------------------- 2. 物化 + 账本 + 模型真读到内容
def _run_scripted_with_docx(tmp_path, turn_id="c1docx00010001"):
    root = tmp_path / "run"
    env = _isolated(root)
    source = _docx(tmp_path / "c1-report.docx")
    relative = f".dsh-attachments/{turn_id}/c1-report.docx"
    script = _script(tmp_path / "script.json", [
        {"toolCalls": [{"name": "doc.read", "arguments": {"path": relative}}],
         "finishReason": "tool_use"},
        {"text": "读到了", "finishReason": "stop"},
    ])
    monkey = pytest.MonkeyPatch()
    events: list[dict] = []
    try:
        for key in ("APPDATA", "LOCALAPPDATA", "HOME", "USERPROFILE", "PET_HARNESS_BIN",
                    "PYTHONPATH"):
            monkey.setenv(key, env[key])
        result = agent_headless.run_agent(
            "读这一轮附上的文档，只回答样本编号。",
            workspace=str(root / "workspace"),
            turn_id=turn_id,
            emit=events.append,
            harness=True,
            harness_script=str(script),
            harness_approval="allow",
            attachments=[str(source)],
            verify=("cmd /c exit 0" if sys.platform == "win32" else "true"),
        )
    finally:
        monkey.undo()
    return result, events, source, root, turn_id, relative


def test_the_docx_lands_in_the_workspace_and_the_ledger_keeps_both_facts(tmp_path):
    result, events, source, root, turn_id, relative = _run_scripted_with_docx(tmp_path)
    assert result.exit_code == 0, events
    staged = root / "workspace" / relative
    assert staged.is_file()
    # 字节就是证据：副本与源文件逐字节相同
    assert staged.read_bytes() == source.read_bytes()

    # 这条事实出现在事件里（脚本读得到），也出现在账本里（事后查得到）
    attached = [event for event in events if event.get("type") == "attachments"]
    assert attached and attached[0]["files"][0]["relative"] == relative
    assert attached[0]["workspaceRoot"] == str(root / "workspace")

    rows = result.trace["attachments"]
    assert rows and rows[0]["stagedPath"] == relative
    source_digest = rows[0]["sourceDigest"]
    assert source_digest == rows[0]["stagedDigest"]
    assert rows[0]["stagedSize"] == len(source.read_bytes())
    assert rows[0]["stagedRoot"] == str(root / "workspace")
    assert rows[0]["mimeSource"] == "suffix"

    # 正文里点了名：模型拿到的文本里有这条工作区相对路径
    assert relative in _payload_text(root)


def test_the_model_reads_the_token_that_only_exists_inside_the_docx(tmp_path):
    _result, events, _source, root, _turn_id, relative = _run_scripted_with_docx(tmp_path)
    calls = [event for event in events
             if event.get("type") == "tool_call" and event.get("tool") == "doc.read"]
    assert calls, events
    assert any(call.get("code") == "succeeded" for call in calls), calls
    outputs = _tool_outputs(root)
    assert outputs, "the harness wrote no tool output for doc.read"
    assert any(DOCX_TOKEN in output for output in outputs), outputs
    assert any(relative in output for output in outputs), outputs


# ------------------------------------------------------- 3. 图片按声明上路
def _image_run(tmp_path, *, vision: dict) -> tuple[subprocess.CompletedProcess, _Endpoint, dict]:
    root = tmp_path / "run"
    env = _isolated(root)
    image = tmp_path / "c1-code.png"
    image.write_bytes(PNG)
    provider = {
        "providerId": "fake",
        "name": "fake",
        "model": "fake",
        "api_key_ref": "",
        "api_key": "sk-not-a-real-key",
        "max_tokens": 256,
        "context_window": 131072,
        "max_output_tokens": 8192,
    }
    provider.update(vision)
    with _Endpoint() as endpoint:
        _write_config(env, base_url=endpoint.url, workspace=root / "workspace",
                      provider=provider)
        proc = _run_cli(env, root / "workspace", "--attach", str(image),
                        "--verify", ("cmd /c exit 0" if sys.platform == "win32" else "true"))
        return proc, endpoint, {"env": env, "root": root}


def test_a_declared_image_capability_puts_the_real_bytes_on_the_wire(tmp_path):
    proc, endpoint, facts = _image_run(
        tmp_path, vision={"vision_same_as_chat": True, "vision_model": "fake"})
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    parts = endpoint.image_parts()
    assert len(parts) == 1, endpoint.text()[:800]
    url = str(parts[0]["image_url"]["url"])
    assert url.startswith("data:image/png;base64,"), url[:64]
    assert base64.b64decode(url.split(",", 1)[1]) == PNG
    assert "没有**发给模型" not in "\n".join(
        event.get("text") or "" for event in _lines(proc))
    statuses = [event.get("text") or "" for event in _lines(proc)
                if event.get("type") == "status"]
    planned = [text for text in statuses if "计划" in text]
    assert planned, statuses
    assert all("没有作为图片送出" not in text and "OCR" not in text
               for text in planned), planned
    accepted = [text for text in statuses if "已随本次请求提交" in text]
    assert accepted, statuses
    assert all("没有作为图片送出" not in text for text in accepted), accepted


def test_an_undeclared_image_capability_keeps_every_image_byte_out(tmp_path):
    # 另配视觉端点 = 用户声明"聊天模型本身不看图" ⇒ 图片字节一次都不许出现
    proc, endpoint, _facts = _image_run(
        tmp_path, vision={"vision_same_as_chat": False, "vision_model": "vision-fake",
                          "vision_base_url": "http://127.0.0.1:9/v1",
                          "vision_api_key_ref": "fake"})
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert endpoint.image_parts() == []
    body = b"".join(endpoint.bodies)
    assert base64.b64encode(PNG) not in body
    text = endpoint.text()
    assert "image not sent" in text
    assert "image_url" not in body.decode("utf-8", "replace")


def test_the_unsent_sentence_says_where_to_change_the_setting():
    """那句话只有一个出处：面板与 headless 说的是同一句，且带可操作下一步。"""
    sent = lane_mod.image_transport_notice(2, True)
    unsent = lane_mod.image_transport_notice(2, False)
    from pet.assistant import harness_context as context_mod

    assert sent == context_mod.image_transport_notice(2, True)
    assert unsent == context_mod.image_transport_notice(2, False)
    assert sent != unsent
    assert "视觉路由" in unsent
    assert "没有" in unsent
    from pet.assistant import image_degrade as degrade_mod

    facts = {"count": 2, "refused": 0, "degraded": degrade_mod.DEGRADE_UNAVAILABLE,
             "engine_note": "本机没有 OCR 模型"}
    planned = agent_headless._image_transport_text(True, facts)
    assert "计划" in planned and "没有作为图片送出" not in planned
    assert planned == lane_mod.image_transport_notice(
        2, True, degraded=degrade_mod.DEGRADE_UNAVAILABLE, engine_note="本机没有 OCR 模型")
    submitted = agent_headless._image_transport_text(True, facts, submitted=True)
    assert "已随本次请求提交" in submitted and "没有作为图片送出" not in submitted
    failed = agent_headless._image_transport_text(True, facts, submitted=False)
    assert "没有作为图片送出" in failed and "OCR" in failed
