# -*- coding: utf-8 -*-
"""Personal Agent v1-alpha：屏幕感知工具（screen_ocr / screen_look）。

覆盖 spec `.scratch/personal-agent/SPEC-v1-alpha-screen.md` 的硬约束：

- 截图必须经注入的 GUI marshal 回调（本文件用假宿主 + 真 QtScreenAccess.marshal
  两条路径断言线程语义，不依赖真实屏幕）；
- screen_look 在视觉未配置 / vision 模块未激活时不注册（fail-closed）；
- 截图只驻留内存，审计只记区域与尺寸、不记内容；
- 防自我捕获复用 `pet/screen_capture` 的 WindowHider（隐藏/还原成对调用）；
- 图片以 PNG 字节 + 尺寸经 runtime.pending_images 传到 providers 的最终回答。
"""

from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path

import pytest
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from pet.chat import agent_screen as screen
from pet.chat import agent_tools as at
from pet.chat import providers
from pet.chat.models import ProviderConfig, WebSearchSettings
from pet.chat.providers import OpenAICompatibleProvider

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-screen"


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


class FakeScreenAccess:
    """假宿主：不碰真实屏幕，记录 marshal / capture / encode 调用。"""

    def __init__(
        self,
        *,
        ocr_text: str = "屏幕上的文字",
        ocr_error: BaseException | None = None,
        capture_error: BaseException | None = None,
        frame: screen.CapturedFrame | None = None,
        png: bytes = PNG_BYTES,
        encoded_size: tuple[int, int] = (800, 600),
    ) -> None:
        self.ocr_text = ocr_text
        self.ocr_error = ocr_error
        self.capture_error = capture_error
        self.frame = frame
        self.png = png
        self.encoded_size = encoded_size
        self.marshal_calls: list[int] = []
        self.capture_calls: list[object] = []
        self.capture_threads: list[int] = []
        self.encode_calls: list[int] = []
        self.ocr_calls = 0

    def marshal(self, fn):
        self.marshal_calls.append(threading.get_ident())
        return fn()

    def capture(self, region):
        self.capture_threads.append(threading.get_ident())
        self.capture_calls.append(region)
        if self.capture_error is not None:
            raise self.capture_error
        if self.frame is not None:
            return self.frame
        return screen.CapturedFrame(
            image=object(),
            width=1920,
            height=1080,
            region=region,
            full_width=1920,
            full_height=1080,
        )

    def encode_png(self, image, *, max_edge):
        self.encode_calls.append(max_edge)
        return self.png, self.encoded_size[0], self.encoded_size[1]

    def ocr(self, image):
        self.ocr_calls += 1
        if self.ocr_error is not None:
            raise self.ocr_error
        return self.ocr_text


def _runtime(access, *, vision: bool = True, audit=None) -> at.AgentRuntime:
    return at.AgentRuntime(screen_access=access, vision_ready=vision, audit=audit)


def _registry(access, *, vision: bool = True, audit=None) -> at.ToolRegistry:
    return at.agent_registry(_runtime(access, vision=vision, audit=audit))


# ---------------------------------------------------------------- 工具注册 / 门控

def test_screen_look_is_fail_closed_without_vision():
    access = FakeScreenAccess()
    without_vision = _registry(access, vision=False)
    assert "screen_ocr" in without_vision.names
    assert "screen_look" not in without_vision.names

    with_vision = _registry(access, vision=True)
    assert "screen_ocr" in with_vision.names
    assert "screen_look" in with_vision.names


def test_screen_tools_are_absent_without_gui_marshal():
    registry = at.agent_registry(at.AgentRuntime())
    assert "screen_ocr" not in registry.names
    assert "screen_look" not in registry.names


def test_screen_look_description_discloses_remote_provider():
    access = FakeScreenAccess()
    registry = _registry(access, vision=True)
    tool = next(item for item in registry.tools if item.name == "screen_look")
    assert "截图会作为图片发给你配置的模型服务" in tool.description


def test_vision_ready_requires_active_vision_module(monkeypatch):
    from pet.chat.models import ChatSettings
    import pet.feature_activation as feature_activation

    class Cfg:
        def chat_settings(self):
            return ChatSettings.defaults()

    monkeypatch.setattr(feature_activation, "is_active", lambda feature_id: False)
    assert screen.vision_ready(Cfg()) is False

    monkeypatch.setattr(feature_activation, "is_active", lambda feature_id: True)
    assert screen.vision_ready(Cfg()) is True


def test_build_agent_runtime_injects_screen_access_and_applies_vision_gate(tmp_path):
    from pet.config import Config

    cfg = Config(tmp_path)
    access = FakeScreenAccess()
    runtime = at.build_agent_runtime(cfg, "", screen_access=access)
    assert runtime is not None
    assert runtime.screen_access is access
    assert runtime.vision_ready is True
    assert "screen_look" in at.agent_registry(runtime).names

    settings = cfg.chat_settings()
    provider = settings.active_config
    provider.vision_same_as_chat = False
    provider.vision_model = ""
    provider.vision_base_url = ""
    cfg.set_chat_settings(settings)
    gated = at.build_agent_runtime(cfg, "", screen_access=access)
    assert gated is not None
    assert gated.vision_ready is False
    registry = at.agent_registry(gated)
    assert "screen_ocr" in registry.names
    assert "screen_look" not in registry.names


def test_vision_ready_false_when_independent_vision_model_missing():
    from pet.chat.models import ChatSettings

    settings = ChatSettings.defaults()
    provider = settings.active_config
    provider.vision_same_as_chat = False
    provider.vision_model = ""
    provider.vision_base_url = ""

    class Cfg:
        def chat_settings(self):
            return settings

    assert screen.vision_ready(Cfg()) is False

    provider.vision_model = "vision-model"
    provider.vision_base_url = "https://vision.example/v1"
    # 独立视觉端点没有视觉 Key（含钥匙串引用）同样按未配置处理。
    assert screen.vision_ready(Cfg()) is False

    provider.vision_api_key = "vision-key"
    assert screen.vision_ready(Cfg()) is True


# ---------------------------------------------------------------- screen_ocr

def test_screen_ocr_uses_marshal_and_returns_ocr_text():
    access = FakeScreenAccess(ocr_text="第一行\n第二行")
    outcome = _registry(access).run("screen_ocr", {})
    assert outcome.ok is True
    assert "第一行" in outcome.text and "第二行" in outcome.text
    assert access.marshal_calls == [threading.get_ident()]
    assert access.capture_calls == [None]
    assert access.ocr_calls == 1


def test_screen_ocr_region_is_passed_through():
    access = FakeScreenAccess()
    outcome = _registry(access).run("screen_ocr", {"region": [10, 20, 300, 400]})
    assert outcome.ok is True
    assert access.capture_calls == [(10, 20, 300, 400)]


def test_screen_ocr_invalid_region_falls_back_to_full_screen_with_note():
    access = FakeScreenAccess()
    outcome = _registry(access).run("screen_ocr", {"region": [1, 2, 3]})
    assert outcome.ok is True
    assert access.capture_calls == [None]
    assert "全屏" in outcome.text


def test_screen_ocr_truncates_to_4000_chars():
    access = FakeScreenAccess(ocr_text="a" * (screen.SCREEN_OCR_MAX_CHARS + 500))
    outcome = _registry(access).run("screen_ocr", {})
    assert outcome.ok is True
    assert "a" * screen.SCREEN_OCR_MAX_CHARS in outcome.text
    assert "a" * (screen.SCREEN_OCR_MAX_CHARS + 1) not in outcome.text
    assert "截断" in outcome.text


def test_screen_ocr_engine_failure_degrades_to_known_code():
    access = FakeScreenAccess(ocr_error=RuntimeError("模型没装"))
    outcome = _registry(access).run("screen_ocr", {})
    assert outcome.ok is False
    assert outcome.code == "screen_ocr_unavailable"
    assert at.UNTRUSTED_NOTE in outcome.text


def test_screen_ocr_capture_failure_uses_capture_code():
    access = FakeScreenAccess(capture_error=RuntimeError("抓屏炸了"))
    outcome = _registry(access).run("screen_ocr", {})
    assert outcome.ok is False
    assert outcome.code == "screen_capture_failed"


def test_screen_ocr_audit_records_region_not_content(tmp_path):
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    access = FakeScreenAccess(ocr_text="这是屏幕里的私密正文")
    outcome = _registry(access, audit=audit).run("screen_ocr", {"region": [10, 20, 300, 400]})
    assert outcome.ok is True
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "私密正文" not in raw
    line = json.loads(raw.splitlines()[0])
    assert line["args"]["region"] == [10, 20, 300, 400]
    assert line["args"]["screen_width"] == 1920
    assert line["args"]["screen_height"] == 1080


# ---------------------------------------------------------------- region 钳制

def test_clamp_region_accepts_inside_region():
    assert screen.clamp_region([10, 20, 300, 400], 1920, 1080) == ((10, 20, 300, 400), "")


def test_clamp_region_rejects_out_of_bounds_to_full_screen():
    region, note = screen.clamp_region([0, 0, 9999, 1080], 1920, 1080)
    assert region is None
    assert "超出屏幕" in note


def test_clamp_region_rejects_malformed_to_full_screen():
    for raw in (None, [], [1, 2, 3], "not-a-region", [1, 2, 2, 1], [float("nan"), 0, 10, 10]):
        region, note = screen.clamp_region(raw, 1920, 1080)
        if raw is None:
            assert region is None and note == ""
        else:
            assert region is None
            assert "全屏" in note


# ---------------------------------------------------------------- screen_look

def test_screen_look_returns_only_size_and_queues_png():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    outcome = at.agent_registry(runtime).run("screen_look", {"question": "我在做什么？"})

    assert outcome.ok is True
    assert outcome.text == at.wrap_untrusted("已截图（800×600）")
    assert access.marshal_calls
    assert access.encode_calls == [screen.SCREEN_LOOK_MAX_EDGE]
    assert len(runtime.pending_images) == 1
    pending = runtime.pending_images[0]
    assert pending.png == PNG_BYTES
    assert (pending.width, pending.height) == (800, 600)
    assert pending.question == "我在做什么？"


def test_screen_look_audit_has_no_question_text(tmp_path):
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True, audit=audit)
    at.agent_registry(runtime).run("screen_look", {"question": "这是很私人的问题"})
    raw = (tmp_path / "audit.jsonl").read_text(encoding="utf-8")
    assert "这是很私人的问题" not in raw
    line = json.loads(raw.splitlines()[0])
    # 屏幕类工具的参数走白名单：自由文本 question 连长度都不记。
    assert "question" not in line["args"] and "question_chars" not in line["args"]
    # 审计记的是“抓了多大一块屏”（抓取帧 1920×1080），不是缩放后的发送尺寸。
    assert line["args"]["screen_width"] == 1920
    assert line["args"]["screen_height"] == 1080


def test_screen_look_encode_failure_is_contained():
    class BadEncode(FakeScreenAccess):
        def encode_png(self, image, *, max_edge):
            raise RuntimeError("编码炸了")

    access = BadEncode()
    runtime = _runtime(access, vision=True)
    outcome = at.agent_registry(runtime).run("screen_look", {})
    assert outcome.ok is False
    assert outcome.code == "screen_capture_failed"
    assert runtime.pending_images == []


# ---------------------------------------------------------------- 图片挂进最终回答

def test_attach_pending_images_builds_content_parts_without_mutating_input():
    messages = [
        {"role": "system", "content": "你是桌宠"},
        {"role": "user", "content": "看看我在做什么"},
    ]
    images = [screen.PendingImage(png=PNG_BYTES, width=800, height=600, question="我在做什么？")]

    out = screen.attach_pending_images(messages, images)

    assert out is not messages
    assert messages[-1]["content"] == "看看我在做什么"
    content = out[-1]["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "看看我在做什么"}
    assert any(part.get("type") == "text" and "我在做什么？" in part.get("text", "") for part in content)
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(image_parts) == 1
    expected = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
    assert image_parts[0]["image_url"]["url"] == expected


def test_attach_pending_images_keeps_existing_content_parts():
    existing = {"type": "image_url", "image_url": {"url": "data:image/png;base64,old"}}
    messages = [{"role": "user", "content": [{"type": "text", "text": "原来的附件"}, existing]}]
    out = screen.attach_pending_images(
        messages,
        [screen.PendingImage(png=PNG_BYTES, width=10, height=10)],
    )
    content = out[-1]["content"]
    assert content[0] == {"type": "text", "text": "原来的附件"}
    assert content[1] == existing
    assert content[-1]["type"] == "image_url"
    assert len([part for part in content if part.get("type") == "image_url"]) == 2


class _FakeEndpoint:
    """按顺序回放响应；记录每次请求体（仅测试用本地 HTTP，不碰外网）。"""

    def __init__(self, responses):
        import http.server

        self.responses = list(responses)
        self.requests: list[dict] = []
        self.auth: list[str | None] = []
        endpoint = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8"))
                endpoint.requests.append(body)
                endpoint.auth.append(self.headers.get("Authorization"))
                kind, *rest = endpoint.responses.pop(0)
                if kind == "json":
                    out = json.dumps({"choices": [{"message": rest[0]}]}).encode()
                    status = 200
                elif kind == "status":
                    status, payload = rest
                    out = str(payload).encode("utf-8")
                else:
                    out = b"".join(
                        b"data: " + json.dumps({"choices": [item]}).encode() + b"\n\n" for item in rest[0]
                    ) + b"data: [DONE]\n\n"
                    status = 200
                self.send_response(status)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"


def _tool_call(call_id, name, arguments):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
    }


def test_provider_attaches_screen_look_image_to_final_user_message():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    config.web_search = WebSearchSettings(enabled=False)
    config.agent = runtime

    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "screen_look", {"question": "看看"})]}),
        ("json", {"role": "assistant", "content": "无需工具"}),
        ("sse", [{"delta": {"content": "看到了"}, "finish_reason": "stop"}]),
    ]) as endpoint:
        config.base_url = endpoint.url
        out = list(OpenAICompatibleProvider().stream(
            [{"role": "user", "content": "看看我现在在做什么"}], config, threading.Event(),
        ))

    assert "".join(item for item in out if isinstance(item, str)) == "看到了"
    final_user = endpoint.requests[-1]["messages"][-1]
    assert final_user["role"] == "user"
    content = final_user["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "看看我现在在做什么"}
    assert any(part.get("type") == "text" and "看看" in part.get("text", "") for part in content)
    image_parts = [part for part in content if part.get("type") == "image_url"]
    assert len(image_parts) == 1
    assert image_parts[0]["image_url"]["url"].startswith("data:image/png;base64,")


# ---------------------------------------------------------------- 每回合抓屏上限（V1B-2）

def test_screen_capture_is_capped_per_turn(tmp_path):
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    access = FakeScreenAccess()
    runtime = _runtime(access, audit=audit)
    registry = at.agent_registry(runtime)

    outcomes = [registry.run("screen_ocr", {}) for _ in range(3)]
    assert [outcome.ok for outcome in outcomes] == [True, True, False]
    assert outcomes[-1].code == "screen_rate_limited"
    assert "这一轮已经看过了" in outcomes[-1].text
    assert at.UNTRUSTED_NOTE in outcomes[-1].text
    assert len(access.capture_calls) == 2

    lines = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3
    assert lines[-1]["code"] == "screen_rate_limited"


def test_screen_look_is_capped_per_turn():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    registry = at.agent_registry(runtime)
    assert registry.run("screen_look", {}).ok is True
    second = registry.run("screen_look", {})
    assert second.ok is False
    assert second.code == "screen_rate_limited"
    assert len(access.capture_calls) == 1
    assert len(runtime.pending_images) == 1


def test_screen_budget_resets_per_turn(tmp_path):
    from pet.config import Config

    cfg = Config(base=tmp_path)
    access = FakeScreenAccess()

    first = at.build_agent_runtime(cfg, "", screen_access=access)
    first_registry = at.agent_registry(first)
    assert first_registry.run("screen_ocr", {}).ok is True
    assert first_registry.run("screen_ocr", {}).ok is True
    assert first_registry.run("screen_ocr", {}).ok is False

    second = at.build_agent_runtime(cfg, "", screen_access=access)
    second_registry = at.agent_registry(second)
    assert second_registry.run("screen_ocr", {}).ok is True
    assert second is not first
    assert second.screen_budget is not first.screen_budget


def test_screen_budget_is_per_runtime_and_not_persisted(tmp_path):
    """V1B-2.2：计数只活在 runtime 上，不进配置、不跨回合共享。"""
    from pet.config import Config

    cfg = Config(base=tmp_path)
    first = at.build_agent_runtime(cfg, "", screen_access=FakeScreenAccess())
    second = at.build_agent_runtime(cfg, "", screen_access=FakeScreenAccess())
    assert first is not None and second is not None
    assert first.screen_budget == {}
    assert second.screen_budget == {}
    assert first.screen_budget is not second.screen_budget
    assert "screen_budget" not in json.dumps(cfg.data, ensure_ascii=False)


def test_missing_budget_container_fails_closed():
    """上限容器缺失/类型不对时拒绝，不让「每回合最多 N 次」静默消失（低 11）。"""
    assert screen._take_budget(None, "ocr", 2) is False
    assert screen._take_budget("not-a-dict", "ocr", 2) is False
    budget = {}
    assert screen._take_budget(budget, "ocr", 2) is True
    assert screen._take_budget(budget, "ocr", 2) is True
    assert screen._take_budget(budget, "ocr", 2) is False
    assert budget == {"ocr": 2}


def test_agent_cannot_control_proactive_watcher():
    """agent 侧不得触碰主动识屏的**监视器面**（工具、开关、生命周期）。

    只放行 `pet/proactive/memory.py` 那颗存储锁助手：ChatMemory 的三层锁直接复用
    它，是记忆功能落地时就写明的既有约定（见 memory.py docstring）。4.4.0 功能模块
    目录化把「监视器 `pet/proactive.py`」与「短期记忆 `pet/proactive_memory.py`」合进
    同一个 `pet/proactive/` 包，于是「按子模块导入存储助手」必然执行父包 `__init__`
    ——这是 main 侧的既定形态，不代表 agent 拿到监视器控制权，故这里按**监视器符号
    与包级导入**来判，而不是按路径前缀。下面同时断言 agent 工具表里没有任何
    proactive/watch 工具，两条一起才是守卫的本体。
    """
    chat_dir = Path(__file__).resolve().parent.parent / "pet" / "chat"
    forbidden = (
        "import pet.proactive\n",
        "from .proactive import",
        "from ..proactive import",
        "ProactiveScreenWatcher",
        "ProactiveLimiter",
        "effective_proactive_config",
    )
    offenders = []
    for path in chat_dir.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        for needle in forbidden:
            if needle in text:
                offenders.append(f"{path.name}: {needle}")
    assert offenders == []

    names = set(at.agent_registry(_runtime(FakeScreenAccess())).names)
    assert not any("proactive" in name or "watch" in name.lower() for name in names)


def test_screen_tools_reject_window_or_process_arguments():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    registry = at.agent_registry(runtime)

    forbidden = (
        {"window": "记事本"},
        {"process": "notepad.exe"},
        {"title": "秘密窗口"},
        {"endpoint": "https://elsewhere.example/v1"},
        {"url": "https://elsewhere.example/v1"},
        {"api_key": "sk-evil"},
    )
    for args in forbidden:
        outcome = registry.run("screen_ocr", args)
        assert outcome.ok is False, args
        assert outcome.code == "screen_unsupported_argument", args
        assert "不支持" in outcome.text
    assert access.capture_calls == []

    # 只盯屏幕类工具的参数表：这条守卫说的是"抓取入口不许被参数改指向"，
    # 不是"全仓工具都不许有 title 参数"（定时任务的 schedule_create.title 是任务标题，
    # 与窗口标题无关，与抓取入口更无关）。
    screen_schema = json.dumps(
        [tool.parameters for tool in registry.tools if tool.name.startswith("screen_")],
        ensure_ascii=False,
    )
    for key in ("window", "process", "title", "endpoint", "url", "api_key"):
        assert f'"{key}"' not in screen_schema


def test_rejected_screen_args_keep_sensitive_values_out_of_audit(tmp_path):
    """被拒绝的敏感参数原值不落审计（三路盲审高 1）。

    拒绝分支也走 ``ToolRegistry.run`` 的审计收口：屏幕类工具的参数只按白名单
    （region 等抓取元信息）记录，window_title / url / api_key 的原文与长度都不写。
    """
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    runtime = _runtime(FakeScreenAccess(), vision=True, audit=audit)
    registry = at.agent_registry(runtime)

    outcome = registry.run("screen_ocr", {
        "window_title": "公司季度财报窗口",
        "url": "https://secret.example/v1/chat",
        "api_key": "sk-live-TOPSECRET",
    })
    assert outcome.code == "screen_unsupported_argument"

    raw = audit.path.read_text(encoding="utf-8")
    for value in ("公司季度财报窗口", "https://secret.example/v1/chat", "sk-live-TOPSECRET"):
        assert value not in raw
    assert "window_title" not in raw and "api_key" not in raw
    line = json.loads(raw.splitlines()[0])
    assert line["code"] == "screen_unsupported_argument"
    assert line["args"] == {}

    # 白名单之内的抓取元信息照旧进审计（区域/尺寸还能被时间线看见）。
    ok = registry.run("screen_ocr", {"region": [0, 0, 100, 100]})
    assert ok.ok is True
    line = json.loads(audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert line["args"]["region"] == [0, 0, 100, 100]
    assert line["args"]["screen_width"] == 1920


def test_screen_region_value_must_be_structured_not_arbitrary_text(tmp_path):
    """复核 F1：白名单键也要校验**值**——字段名挡不住字符串原文。

    ``region: "PRIVATE_WINDOW_TITLE"`` 走白名单进审计，旧实现按普通字符串把原文
    写进 JSONL。修复后只有结构校验通过的 4 元数值矩形才落审计，其余记 ``<invalid>``。
    """
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    registry = at.agent_registry(_runtime(FakeScreenAccess(), vision=True, audit=audit))

    # 任意字符串（含被禁止的窗口标题口径）：原文一个字符都不进审计。
    registry.run("screen_ocr", {"region": "PRIVATE_WINDOW_TITLE"})
    registry.run("screen_ocr", {"region": {"title": "另一个窗口标题"}})
    registry.run("screen_ocr", {"region": [1, 2, 3]})
    raw = audit.path.read_text(encoding="utf-8")
    for value in ("PRIVATE_WINDOW_TITLE", "另一个窗口标题", "title"):
        assert value not in raw
    regions = [json.loads(line)["args"]["region"]
               for line in raw.splitlines() if line.strip()]
    assert regions == ["<invalid>", "<invalid>", "<invalid>"]

    # 规范形态照旧可读：4 元数值列表原样归一（含 clamp_region 也接受的 JSON 字符串写法）。
    # 每次抓屏都消耗本回合预算，合法形态另起一个运行时（预算归零）。
    fresh = at.agent_registry(_runtime(FakeScreenAccess(), vision=True, audit=audit))
    ok = fresh.run("screen_ocr", {"region": [10, 20, 300, 400]})
    assert ok.ok is True
    line = json.loads(audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert line["args"]["region"] == [10, 20, 300, 400]
    ok = fresh.run("screen_ocr", {"region": "[1, 2, 30, 40]"})
    assert ok.ok is True
    line = json.loads(audit.path.read_text(encoding="utf-8").splitlines()[-1])
    assert line["args"]["region"] == [1, 2, 30, 40]


# ---------------------------------------------------------------- 视觉端点路由（V1B-4）

def _independent_config(endpoint, *, chat_key="chat-key", vision_key="vision-key"):
    config = ProviderConfig("t", base_url=endpoint.url, model="chat-m", api_key=chat_key)
    config.web_search = WebSearchSettings(enabled=False)
    config.vision_same_as_chat = False
    config.vision_model = "vision-m"
    config.vision_base_url = endpoint.url
    config.vision_api_key = vision_key
    return config


def _queue_screen_look(runtime):
    at.agent_registry(runtime).run("screen_look", {"question": "看看"})
    assert len(runtime.pending_images) == 1


def _has_image_url(body) -> bool:
    return "image_url" in json.dumps(body, ensure_ascii=False)


def test_independent_vision_route_posts_to_vision_endpoint():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    _queue_screen_look(runtime)
    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "screen_look", {"question": "看看"})]}),
        ("json", {"role": "assistant", "content": "无需工具"}),
        ("json", {"role": "assistant", "content": "画面里有一只鱼"}),
        ("sse", [{"delta": {"content": "看到了"}, "finish_reason": "stop"}]),
    ]) as endpoint:
        config = _independent_config(endpoint)
        config.agent = runtime
        out = list(OpenAICompatibleProvider().stream(
            [{"role": "user", "content": "看看我现在在做什么"}], config, threading.Event(),
        ))

    assert "".join(item for item in out if isinstance(item, str)) == "看到了"
    vision_indexes = [i for i, body in enumerate(endpoint.requests) if body.get("model") == "vision-m"]
    assert len(vision_indexes) == 1
    vision_index = vision_indexes[0]
    assert _has_image_url(endpoint.requests[vision_index])
    assert endpoint.auth[vision_index] == "Bearer vision-key"

    final = endpoint.requests[-1]
    assert final["model"] == "chat-m"
    assert not _has_image_url(final)
    assert endpoint.auth[-1] == "Bearer chat-key"
    system_text = final["messages"][0]["content"]
    assert "截图描述" in system_text
    assert at.UNTRUSTED_NOTE in system_text


def test_independent_vision_failure_never_falls_back(tmp_path):
    audit = at.AgentAuditLog(tmp_path / "audit.jsonl")
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True, audit=audit)
    _queue_screen_look(runtime)
    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "screen_look", {"question": "看看"})]}),
        ("json", {"role": "assistant", "content": "无需工具"}),
        ("status", 500, '{"error": {"message": "boom"}}'),
        ("sse", [{"delta": {"content": "没看清"}, "finish_reason": "stop"}]),
    ]) as endpoint:
        config = _independent_config(endpoint)
        config.agent = runtime
        out = list(OpenAICompatibleProvider().stream(
            [{"role": "user", "content": "看看我现在在做什么"}], config, threading.Event(),
        ))

    assert "".join(item for item in out if isinstance(item, str)) == "没看清"
    final = endpoint.requests[-1]
    assert final["model"] == "chat-m"
    assert not _has_image_url(final)
    system_text = final["messages"][0]["content"]
    assert "看图失败" in system_text
    assert "没拿到画面描述" in system_text
    assert "HTTP 500" in system_text
    # 失败说明不得泄漏 URL / Key / 异常原文
    assert "127.0.0.1" not in system_text
    assert "boom" not in system_text
    assert "vision-key" not in system_text

    records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    failed = [row for row in records if row["tool"] == "screen_look_describe"]
    assert failed and failed[-1]["ok"] is False
    assert failed[-1]["code"] == "vision_endpoint_failed"


def test_vision_endpoint_uses_vision_key_only():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    _queue_screen_look(runtime)
    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "screen_look", {})]}),
        ("json", {"role": "assistant", "content": "无需工具"}),
        ("json", {"role": "assistant", "content": "描述"}),
        ("sse", [{"delta": {"content": "好"}, "finish_reason": "stop"}]),
    ]) as endpoint:
        config = _independent_config(endpoint)
        config.agent = runtime
        list(OpenAICompatibleProvider().stream(
            [{"role": "user", "content": "看看屏幕"}], config, threading.Event(),
        ))

    vision_indexes = [i for i, body in enumerate(endpoint.requests) if body.get("model") == "vision-m"]
    assert vision_indexes
    for index in vision_indexes:
        assert endpoint.auth[index] == "Bearer vision-key"
    chat_indexes = [i for i, body in enumerate(endpoint.requests) if body.get("model") == "chat-m"]
    assert chat_indexes
    for index in chat_indexes:
        assert endpoint.auth[index] == "Bearer chat-key"
        assert not _has_image_url(endpoint.requests[index])


def test_chat_inline_route_keeps_existing_behaviour():
    provider = ProviderConfig("t", base_url="https://chat.example/v1", model="kimi-vision", api_key="ck")
    assert screen.vision_route(provider) == "chat_inline"

    messages = [{"role": "user", "content": "看看"}]
    out = screen.attach_pending_images(
        messages, [screen.PendingImage(png=PNG_BYTES, width=10, height=10)],
    )
    assert _has_image_url(out)


def test_derived_vision_model_route_uses_vision_model_name():
    access = FakeScreenAccess()
    runtime = _runtime(access, vision=True)
    _queue_screen_look(runtime)
    with _FakeEndpoint([
        ("json", {"role": "assistant", "content": "", "tool_calls": [_tool_call("c1", "screen_look", {})]}),
        ("json", {"role": "assistant", "content": "无需工具"}),
        ("json", {"role": "assistant", "content": "描述"}),
        ("sse", [{"delta": {"content": "好"}, "finish_reason": "stop"}]),
    ]) as endpoint:
        config = ProviderConfig("t", base_url=endpoint.url, model="deepseek-v4-flash", api_key="chat-key")
        config.web_search = WebSearchSettings(enabled=False)
        config.agent = runtime
        assert screen.vision_route(config) == "vision_endpoint"
        list(OpenAICompatibleProvider().stream(
            [{"role": "user", "content": "看看屏幕"}], config, threading.Event(),
        ))

    vision = [body for body in endpoint.requests if body.get("model") == "deepseek-v4-flash-vision-exp"]
    assert len(vision) == 1
    assert _has_image_url(vision[0])
    final = endpoint.requests[-1]
    assert final["model"] == "deepseek-v4-flash"
    assert not _has_image_url(final)


# ---------------------------------------------------------------- 真 Qt 适配器

class _FakeScreen:
    def geometry(self):
        return QRect(0, 0, 1920, 1080)

    def devicePixelRatio(self):
        return 1.0


class _FakeHider:
    def __init__(self):
        self.hides = 0
        self.restores = 0

    def hide_all(self):
        self.hides += 1

    def restore_all(self):
        self.restores += 1


def test_qt_screen_access_marshals_capture_to_gui_thread_and_hides_windows(qt_app):
    from pet.chat.widgets import QtScreenAccess

    hider = _FakeHider()
    image = QImage(1920, 1080, QImage.Format.Format_RGB32)
    image.fill(0xFF336699)
    capture_threads: list[int] = []
    result: dict[str, object] = {}
    main_thread = threading.get_ident()

    def grabber(_screen):
        capture_threads.append(threading.get_ident())
        return image

    access = QtScreenAccess(
        hider_factory=lambda: hider,
        grabber=grabber,
        screen_getter=lambda: _FakeScreen(),
        settler=lambda _screen: None,
    )

    def work():
        result["frame"] = access.marshal(lambda: access.capture(None))

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    deadline = time.monotonic() + 10.0
    while worker.is_alive() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    worker.join(timeout=1.0)

    assert not worker.is_alive(), "GUI marshal 没有在事件循环里完成"
    assert capture_threads == [main_thread]
    assert hider.hides == 1 and hider.restores == 1
    frame = result["frame"]
    assert frame.width == 1920 and frame.height == 1080
    assert frame.region is None


def test_qt_screen_access_crops_valid_region(qt_app):
    from pet.chat.widgets import QtScreenAccess

    image = QImage(1920, 1080, QImage.Format.Format_RGB32)
    image.fill(0xFF336699)
    access = QtScreenAccess(
        hider_factory=lambda: _FakeHider(),
        grabber=lambda _screen: image,
        screen_getter=lambda: _FakeScreen(),
        settler=lambda _screen: None,
    )

    frame = access.capture((10, 20, 110, 220))
    assert frame.region == (10, 20, 110, 220)
    assert frame.width == 100 and frame.height == 200


def test_qt_screen_access_out_of_bounds_region_falls_back_to_full(qt_app):
    from pet.chat.widgets import QtScreenAccess

    image = QImage(1920, 1080, QImage.Format.Format_RGB32)
    image.fill(0xFF336699)
    access = QtScreenAccess(
        hider_factory=lambda: _FakeHider(),
        grabber=lambda _screen: image,
        screen_getter=lambda: _FakeScreen(),
        settler=lambda _screen: None,
    )

    frame = access.capture((0, 0, 3000, 1080))
    assert frame.region is None
    assert frame.width == 1920 and frame.height == 1080
    assert "全屏" in frame.note


# ---------------------------------------------------------------- Qt 隔离

def test_providers_and_agent_screen_do_not_import_qt():
    import re

    pattern = re.compile(r"^\s*(?:from|import)\s+(?:PySide6|PyQt)", re.MULTILINE)
    for module in (providers, screen):
        source = Path(module.__file__).read_text(encoding="utf-8")
        assert "PySide6" not in source
        assert "PyQt" not in source
        assert pattern.search(source) is None
