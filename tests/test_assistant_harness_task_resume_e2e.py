# -*- coding: utf-8 -*-
"""真引擎端到端：「继续这条」走**真的** `pet-harness` 进程，不是替身 client。

为什么需要这一条：`tests/test_assistant_task_resume.py` 用替身 client 断言字节（方法名、
`identity.turnId`、`taskId`、`prompt`），它证明的是产品**怎么发**，证明不了引擎**怎么答**。
本文件把整条链路接上真进程：

* 真 `pet-harness serve`（`PET_HARNESS_BIN` 指到的那一份构建；测试自己打印它的 sha256）
  与真 RPC（`session.submit` → 事件流 → `task.list` / `task.read` / `task.resume`）；
* 父回合的模型是内核自带的 `test-scripted` provider（脚本化、不出网）；
* 角色子任务的模型是**本文件自己起的 loopback** OpenAI 兼容端点（SSE，`127.0.0.1:0`，
  `authMode: none`，一个字节都不出这台机器）：角色子任务的 provider 由引擎按连接目录的
  自动角色模型选择真构造、真发请求（模型需声明 `toolCalling` supported），所以"它跑过一轮"
  是端点收到的那条请求，不是引擎的自我介绍；
* 连接/角色文档由 `config.patch` 写进去（产品设置页走的是同一条 RPC），不是手改库。

父回合怎么被按住：脚本里那一句是 `test.gate`（`--test-tools` 注册的测试工具，与
`test.sleep` 同一个 opt-in 面）。它连上本用例起的 loopback 端口、写下 `armed`（父回合
此刻**确定**还开着），然后阻塞到用例 `release()`。`test.sleep 45000` 那种"猜一个够长的
时长"在慢机上可能先收尾（子任务跟着被取消），在快机上白等 45 秒（五条用例约 4 分钟）；
闸门的两个边沿都由用例决定，父回合开多久取决于断言跑多久。放行之后脚本走到收尾那一轮，
`turn_terminal` 才是"父回合结束了"的证据。

五条用例（前三条是批量形状在真链路上的三个事实）：

1. **`shards: 3` 真的展开成 3 个 child**：`task.spawn` 回执 `3 children are running`，
   `task.list` 里 3 个 id 互不相同的 child（默认为 `read_only`，自动角色都是 `planner`）都 `settled/committed`，
   且 loopback 端点收到的 3 条请求里 `筛第 k 份用例（1/3）`/`（2/3）`/`（3/3）` 各自只出现
   在一条请求里——每片真拿到了自己那份文本。
   历史：这个形状原先在真链路上被拒（`Spawn::prepare` 只校验单任务形状，见
   `crates/pet-tools/src/tasks.rs:863`；`tasks` 的分派在 `execute`），本条先钉的是那句拒绝；
   引擎把 `prepare` 改成与 `execute` 同一个入口（`spawn_shape(arguments, ctx)?`）之后，
   按当时写下的约定翻成了正向断言。
2. **不带 `shards` 的 2 项批量**也过真入口：2 个 id 不同的 child，各自拿到 `写材料 A` /
   `写材料 B`。
3. **展平后 5 件的批量被拒**：`invalid_input` + "`shards` expands this batch to 5 children …
   at most 4"，`task.list` **零 child**，端点零请求（一件都没创建，更没跑）。
4. **真续跑**：一个带角色的 child 真的跑完、真的 `settled` → `client.resume_child` 真发
   `task.resume` → 服务端受理（`status: running`），仍是**同一个** child 会话与分支，
   第二次续跑被拒（"still `running` … one job must not run twice"）→ 没有双跑：loopback
   端点一共只收到两次请求（第一轮一次、续跑一轮一次）。
5. **拒绝不许读成成功**：无角色的 child（没有执行快照）续跑被服务端明确拒绝
   （`-32602 data.reason=not_resumable`），`task_resume.run()` 把它翻译成中文原因、并把
   服务端原话留在 `detail`；父回合结束之后再续同一行同样被拒，产品的已知-回合已结束那条
   路径（`run()` 的 `parent_turn != live_turn`）给出"父回合已经结束"那句。

边界（与结论同读）：

* 模型是脚本化的、端点在本机 loopback 上：本文件不联网、不碰真实服务商、不读用户目录
  （`tests.test_harness_client_support.isolated` 把 APPDATA/TEMP 全锁进 tmp）；
* 二进制缺件是**环境缺件**（模块级 skipif）；跑起来之后的任何一步读不到都是失败，不降级；
* 跑之前把 `PET_HARNESS_BIN` 指向**承载 `task.resume` 与 `test.gate` 的那一份构建**：
  定位器把打包槽（`target/package/release`）排在 `target/debug` 前面，包里没有这些方法/工具
  时每条用例都会红成 `-32601 unknown method task.resume`（夹具会在起世界时先说清是哪一份
  构建缺了它）或"父回合没有被闸门按住"（闸门那条会点名跑的是哪一份构建）；
* 收尾按 argv 里的 profile 认进程：`close()` 之后那些 `pet-harness` 进程必须真的没了
  （`wait_gone`），不是睡一觉当成没了。
* **P 侧 UI 路径不在本文件覆盖内**：这里用 `HarnessClient` 直接说话，覆盖的是引擎 +
  客户端 + `task_resume.run()` 的产品入口；用户在面板上点「继续」那条路（按钮可用性、
  行内确认、状态行文案）要另立一条 UI 用例，不能拿本文件当 UI 覆盖。
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pet.assistant import task_resume
from pet.harness_client import locate_pet_harness
from pet.harness_client.client import HarnessClient, Submission
from pet.harness_client.errors import HarnessRpcError

from tests.test_harness_client_support import (
    child_env,
    harness_binary,
    isolated,
    make_identity,
    wait_gone,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None and not os.environ.get("PET_HARNESS_BIN", "").strip(),
    reason="pet-harness is not built on this machine")

#: 续跑指令：它必须真的到引擎里，也要能从 loopback 端点收到的那条请求里读回来。
RESUME_PROMPT = "接着上次的进展，把第二段也写出来"
#: 无角色 child 的模型回答（脚本里就是这么写的）。
LOOPBACK_ANSWER = "这一份的结论"
#: 鱼群关闭时无角色 child 沿用父回合的脚本 provider，回答来自脚本下一轮。
PLAIN_ANSWER = "无角色的回答"

FACTS = {"contextWindow": {"value": 32768, "source": "user"},
         "maxOutputTokens": {"value": 4096, "source": "user"},
         "toolCalling": {"state": "supported", "source": "user"}}


# --------------------------------------------------------------- loopback 端点
def _sse(payload: dict) -> bytes:
    return b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n"


class LoopbackProvider:
    """一个 OpenAI 兼容的聊天端点（SSE），跑在 loopback 上，记录收到的每条请求。

    角色子任务的 provider 由引擎自己构造：它按连接文档的 `baseUrl` 发真请求，所以
    "这个 child 跑过几轮"= 这里收到几条请求。数量是判据（不双跑），不是旁注。

    `hold` 是"这条请求先扣住"的判据：命中的请求停在这里，直到 `release()`。这让"某一轮
    真的还在跑"变成一个事件（续跑的第二枪必须撞上仍在跑的那一轮），而不是给每条请求
    垫一段固定的 sleep 去赌它还没跑完。
    """

    #: 被扣住的请求最多等多久。到点照常回包——这个上限只保证世界不会永久卡死，
    #: 用例本身在此之前已经因为等不到那个事件而失败了。
    HOLD_TIMEOUT_S = 60.0

    def __init__(self, *, hold=None) -> None:
        self._hold = hold
        self._arrived = threading.Event()
        self._released = threading.Event()
        self._lock = threading.Lock()
        self._bodies: list[dict] = []
        self._server: ThreadingHTTPServer | None = None
        self.port = 0

    # ---- 生命周期
    def start(self) -> "LoopbackProvider":
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):  # 端点自己不留日志：判据在 owner._bodies 里
                return

            def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 的约定
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                try:
                    request_body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    request_body = {}
                with owner._lock:
                    owner._bodies.append(request_body)
                if owner._hold is not None and owner._hold(request_body):
                    owner._arrived.set()
                    owner._released.wait(owner.HOLD_TIMEOUT_S)
                reply = b"".join([
                    _sse({"id": "chatcmpl-loopback", "object": "chat.completion.chunk",
                          "created": 0, "model": "loopback-model",
                          "choices": [{"index": 0,
                                       "delta": {"role": "assistant", "content": LOOPBACK_ANSWER},
                                       "finish_reason": None}]}),
                    _sse({"id": "chatcmpl-loopback", "object": "chat.completion.chunk",
                          "created": 0, "model": "loopback-model",
                          "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}),
                    _sse({"id": "chatcmpl-loopback", "object": "chat.completion.chunk",
                          "created": 0, "model": "loopback-model", "choices": [],
                          "usage": {"prompt_tokens": 120, "completion_tokens": 10,
                                    "total_tokens": 130}}),
                    b"data: [DONE]\n\n",
                ])
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("content-length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        # 被扣住的请求先松开：收尾不该等它那 60 秒预算。
        self._released.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ---- 判据
    def requests(self) -> list[dict]:
        with self._lock:
            return list(self._bodies)

    def count(self) -> int:
        with self._lock:
            return len(self._bodies)

    def wait_held(self, *, timeout: float = 30.0) -> None:
        """等那条被扣住的请求真的到端点；到不了是失败，不是"大概还没到"。"""
        if not self._arrived.wait(timeout):
            raise AssertionError(
                f"被扣住的请求没有到端点（端点一共收到 {self.count()} 条请求）")

    def release(self) -> None:
        """放行被扣住的那条请求。"""
        self._released.set()


class Gate:
    """`test.gate` 的对端：工具连上来（父回合确定被按住），阻塞到 `release()`（用例做完了）。

    为什么不用 `test.sleep 45000`：那个数字是猜的。慢机上父回合可能先收了尾（子任务跟着
    被取消），快机上每条用例白等 45 秒；五条用例约 4 分钟，全花在这句固定时长上。这里两个
    边沿都是事件——工具写下 `armed` 才算按住，`release()` 之后它才继续；用例等的是真事。
    """

    def __init__(self) -> None:
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(1)
        self.port = int(self._listener.getsockname()[1])
        self._armed = threading.Event()
        self._lock = threading.Lock()
        self._conn: socket.socket | None = None
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        try:
            conn, _ = self._listener.accept()
        except OSError:  # stop() 关掉了监听：没有工具会再来
            return
        conn.settimeout(10.0)
        line = b""
        try:
            while not line.endswith(b"\n"):
                chunk = conn.recv(64)
                if not chunk:
                    break
                line += chunk
        except OSError:
            line = b""
        with self._lock:
            self._conn = conn
        if line.strip() == b"armed":
            self._armed.set()

    @property
    def armed(self) -> bool:
        return self._armed.is_set()

    def wait_armed(self, *, timeout: float = 30.0) -> None:
        """等父回合真的被按住；等不到是失败，并点名跑的是哪一份构建。"""
        if not self._armed.wait(timeout):
            raise AssertionError(
                "父回合没有被闸门按住：`test.gate` 没有被调用。它是 `--test-tools` 注册的"
                "测试工具；这份引擎里没有它时，父回合那一轮拿到的是 unknown tool，不是一次"
                "阻塞。PET_HARNESS_BIN="
                f"{os.environ.get('PET_HARNESS_BIN')!r}，定位到的是 {locate_pet_harness()}；"
                "重建 pet-harness 后重跑")

    def release(self) -> None:
        """放行：端点写出那一行，工具读到才返回（送不到就红，不静默当成放过了）。"""
        self.wait_armed()
        with self._lock:
            conn = self._conn
        if conn is None:
            raise AssertionError("闸门被按住了却找不到那条连接")
        try:
            conn.sendall(b"go\n")
        except OSError as error:
            raise AssertionError(f"放行没送到 test.gate：{error}") from error

    def stop(self) -> None:
        with self._lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            with contextlib.suppress(OSError):
                conn.close()
        with contextlib.suppress(OSError):
            self._listener.close()


def connections_document(port: int, *, school: bool = True) -> dict:
    """一条 loopback 连接 + 一条鱼群角色（`executor`）。形状与产品写下的那份一致。

    旧 `fishSchool.roles[].modelRef` 只用于兼容读取；自动角色模型按 `assistantModelRef` /
    连接目录挑选（`toolCalling` 声明为 supported 才能入选）。
    """
    return {
        "connections": [
            {"connectionId": "conn:loopback", "label": "本机回环",
             "protocol": "openai_chat", "baseUrl": f"http://127.0.0.1:{port}/v1",
             "authMode": "none",
             "models": [{"id": "loopback-model", "facts": dict(FACTS)}]},
        ],
        "assistantModelRef": {"connectionId": "conn:loopback", "modelId": "loopback-model"},
        "sessionModelRefs": {},
        "fishSchool": ({"enabled": True, "roles": [
            {"roleId": "executor", "name": "力工肥鱼", "kind": "executor",
             "modelRef": {"connectionId": "conn:loopback", "modelId": "loopback-model"},
             "enabled": True},
        ]} if school else {"enabled": False}),
    }


def _hold(gate: Gate) -> dict:
    """按住父回合的那一次工具调用：带闸门端口，父回合停在这里直到用例 `release()`。"""
    return {"name": "test.gate", "arguments": {"port": gate.port}}


# ------------------------------------------------------------------ 真进程世界
class World:
    """一个真 `serve --stdio` 进程、一条真连接、一个 loopback 端点、一道闸门、一份角色文档。"""

    def __init__(self, tmp_path: Path, provider: LoopbackProvider, gate: Gate,
                 client: HarnessClient, identity, workspace: Path, script: Path) -> None:
        self.tmp = tmp_path
        self.provider = provider
        self.gate = gate
        self.client = client
        self.identity = identity
        self.workspace = workspace
        self.script = script
        self.turn_id = ""

    # ---- 回合
    def start_turn(self, *, text: str = "开始派活", timeout: float = 90.0) -> str:
        self.client.attach(self.identity)
        self.client.submit(Submission(self.identity, _submission_id(self.identity), {"text": text}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                item = self.client.next_event(timeout=0.5)
            except Exception:  # noqa: BLE001 - 还没有事件就是还没有，继续等
                continue
            turn_id = str(getattr(getattr(item, "identity", None), "turn_id", "") or "")
            if turn_id:
                self.turn_id = turn_id
                return turn_id
        raise AssertionError("回合没有起来：事件流里没有带 turnId 的那一条")

    def drain_until_terminal(self, *, timeout: float = 90.0) -> None:
        """等到**本回合**的 `turn_terminal`；别人的终态（例如子任务的）不算数。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                item = self.client.next_event(timeout=1.0)
            except Exception:  # noqa: BLE001
                continue
            if str(getattr(item, "category", "")) != "turn_terminal":
                continue
            turn_id = str(getattr(getattr(item, "identity", None), "turn_id", "") or "")
            if not turn_id or turn_id == self.turn_id:
                return
        raise AssertionError("回合没有收尾：等不到 turn_terminal")

    def end_turn(self, *, timeout: float = 60.0) -> None:
        """结束这一回合（父回合结束是"续不了"那条判据的前提，不是副作用）。

        闸门还按着就放行，让脚本自己走到收尾那一轮；没按上（工具没跑、或回合已自己收了尾）
        就按产品入口 `cancel` 一次。两条路都落到真的终态：前一条等 `turn_terminal`，后一条
        把 `-32042 not_attached` 读成"它已经结束了"（那**就是**已结束，不是失败，不重试）。
        """
        if self.gate.armed:
            self.gate.release()
            self.drain_until_terminal(timeout=timeout)
            return
        try:
            self.client.cancel(self.identity, turn_id=self.turn_id, reason="user_stop")
        except HarnessRpcError as error:
            if getattr(error, "code", None) != -32042:
                raise
            return
        self.drain_until_terminal(timeout=timeout)

    # ---- 读侧
    def children(self):
        assert self.turn_id, "还没有回合"
        return self.client.list_tasks(self.identity, turn_id=self.turn_id)

    def wait_children(self, predicate, *, timeout: float = 60.0, what: str = ""):
        """轮询 `task.list` 直到 predicate 命中；超时是失败，不是"大概没起来"。"""
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.children()
            if predicate(last):
                return last
            time.sleep(0.25)
        raise AssertionError(f"等不到{what or '子任务的那个状态'}：{last}")

    def read(self, task_id: str):
        return self.client.read_child(self.identity, task_id, turn_id=self.turn_id)


def _submission_id(identity) -> str:
    return "submission:e2e-" + hashlib.sha256(
        f"{identity.session_id}|{time.time_ns()}".encode("utf-8")).hexdigest()[:16]


@contextlib.contextmanager
def _world(tmp_path: Path, *, turns, name: str, hold=None, school: bool = True):
    """起一份真引擎世界（端点 + 闸门 + serve + 角色文档），退出时收干净自己起的进程。

    `turns` 是 `turns(gate) -> list`：脚本里那句按住父回合的调用要带闸门的端口，所以脚本
    只能在闸门起来之后写。`hold` 是 loopback 端点"先扣住这条请求"的判据（只有续跑那条
    用例需要）。
    """
    provider = LoopbackProvider(hold=hold).start()
    gate = Gate()
    profile = f"profile:resume-e2e-{name}"
    script = write_script(tmp_path, turns(gate))
    root = Path(tmp_path) / "store"
    workspace = Path(tmp_path) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "notes.txt").write_text("材料\n", encoding="utf-8")
    env = child_env(tmp_path)
    env["PET_HARNESS_BIN"] = str(locate_pet_harness())
    client = None
    try:
        with isolated(tmp_path):
            client = HarnessClient.open_stdio(
                str(root), env=env, script=str(script), approval="allow",
                workspace=str(workspace), backend_id="backend:local-harness",
                profile_id=profile,
                extra_args=["--test-tools", "--task-children", "4"], request_timeout=60.0)
            _patch_connections(client, provider.port, school=school)
            _assert_task_resume_is_published(client)
            yield World(tmp_path, provider, gate, client,
                        make_identity(f"session:resume-e2e-{name}", profile=profile),
                        workspace, script)
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            provider.stop()
            gate.stop()
            leftovers = wait_gone(profile, timeout=20.0)
            assert not leftovers, f"收尾没清干净：profile {profile} 还有进程 {leftovers}"


def _patch_connections(client, port: int, *, school: bool = True) -> None:
    """把连接/角色文档写进引擎（`config.patch`，产品设置页同一条 RPC）。"""
    current = dict(client.call("config.get", {"namespace": "harness.connections"}) or {})
    reply = dict(client.call("config.patch", {
        "namespace": "harness.connections",
        "expectedRevision": int(current.get("revision") or 0),
        "patch": connections_document(port, school=school),
        "mutationId": "mutation:resume-e2e-seed",
    }) or {})
    assert reply.get("kind") == "config.patch", reply
    assert reply.get("activation") == "applied", reply


def _assert_task_resume_is_published(client) -> None:
    """这份引擎必须真的发布 `task.resume`——用错了构建要在这里说出来，不是后面逐条红。

    为什么要先探一次：定位器把**打包槽**（`target/package/release`）排在随手 `cargo build`
    的 `target/debug` 前面，所以"带没带 `PET_HARNESS_BIN`"决定了跑的是哪一份。旧包里没有
    这个方法，后面每条用例都会红成 `-32601 unknown method task.resume`；先说清是哪一份构建
    缺了它，比让读者自己猜要省一次排障。
    """
    located = locate_pet_harness()
    try:
        client.call("task.resume", {})
    except HarnessRpcError as error:
        assert error.code != -32601, (
            f"这份引擎不发布 task.resume（{error.message}）："
            f"PET_HARNESS_BIN={os.environ.get('PET_HARNESS_BIN')!r}，"
            f"定位到的是 {located}；续跑要用承载这个方法的构建")
        return
    raise AssertionError("task.resume 接受了空参数：协议校验没有生效")


# ---------------------------------------------------------------------- 用例
def test_the_engine_under_test_is_the_build_the_environment_names():
    """这一份结论只对**这一个**二进制成立：sha256 与 mtime 打出来，指名的必须是它。"""
    located = locate_pet_harness()
    assert located.is_file(), located
    digest = hashlib.sha256(located.read_bytes()).hexdigest()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(located.stat().st_mtime))
    print(f"harness binary: {located.resolve().as_posix()} sha256:{digest} mtime:{stamp}",
          flush=True)
    override = os.environ.get("PET_HARNESS_BIN", "").strip()
    if override:
        named = Path(override).expanduser()
        if named.is_dir():
            named = named / located.name
        assert named.is_file(), named
        assert located.resolve() == named.resolve(), (located, named)
        assert digest == hashlib.sha256(named.read_bytes()).hexdigest(), named


def test_a_real_shards_batch_becomes_three_children_with_their_own_share_text(tmp_path):
    """`tasks: [{…, "shards": 3}]` 在真链路上**真的**展开成 3 个 child，各带自己的 `（k/3）`。

    这一条原先钉的是"真链路被拒"（`Spawn::prepare` 只校验单任务形状，批量在 prepare 处就被拒
    成 "`task` is the instruction the child works on; it cannot be empty"）。引擎已修：
    `crates/pet-tools/src/tasks.rs:863` 的 `prepare` 现在与 `execute` 走同一个入口
    （`spawn_shape(arguments, ctx)?`），批量形状（含 `shards`）在 prepare 阶段就通过校验，
    于是这条用例按它自己 docstring 的约定翻成正向断言。

    判据全部来自真链路：

    * `task.spawn` 的回执是 `3 children are running`；
    * `task.list` 里有 **3 个** child、id 互不相同、自动角色都是 `planner`、都 `settled/committed`；
    * 每个 child 自己收到的指令带**它那一片**的标记：loopback 端点收到的 3 条请求里，
      `筛第 k 份用例（1/3）`/`（2/3）`/`（3/3）` 各自只出现在**一条**请求里 —— 这是"每个
      child 真拿到了自己那份文本"，不是回执里的一句承诺。
    """
    def turns(gate: Gate):
        return [
            {"text": "", "toolCalls": [
                {"name": "task.spawn", "arguments": {
                    "shared": {"goal": "三份用例各自给出结论"},
                    "tasks": [{"roleId": "executor", "task": "筛第 k 份用例", "shards": 3}],
                }},
                # 父回合停在闸门上：三个分片因此有时间真的跑完，用例做完再放行。
                _hold(gate),
            ], "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
            {"text": "父回合收尾", "finishReason": "stop", "inputTokens": 1000,
             "outputTokens": 8},
        ]

    with _world(tmp_path, turns=turns, name="shards") as world:
        world.start_turn()
        world.gate.wait_armed()
        (spawned,) = _tool_results_until(world, want=1, timeout=60.0)
        assert spawned.get("outcome") == "succeeded", spawned
        assert str(spawned.get("summary") or "") == "3 children are running", spawned

        listing = world.wait_children(
            lambda found: len(found.children) == 3 and all(
                c.phase not in ("spawned", "running", "queued") for c in found.children),
            timeout=60.0, what="三个分片的终态")
        children = list(listing.children)
        assert len({c.task_id for c in children}) == 3, [c.task_id for c in children]
        assert {c.role_id for c in children} == {"planner"}, [c.role_id for c in children]
        assert all(c.result_status == "committed" for c in children), (
            [(c.task_id, c.result_status) for c in children])
        assert len({c.child_session_id for c in children}) == 3, (
            "三个分片必须是三个独立的 child 会话："
            f"{[c.child_session_id for c in children]}")

        # 每片自己的文本：端点收到的每条请求里，只有它那一个 k 的标记。
        bodies = [json.dumps(body, ensure_ascii=False) for body in world.provider.requests()]
        assert len(bodies) == 3, f"三个分片各跑一轮：端点收到 {len(bodies)} 条请求"
        for share in (1, 2, 3):
            mark = f"筛第 k 份用例（{share}/3）"
            holders = [index for index, body in enumerate(bodies) if mark in body]
            assert len(holders) == 1, (
                f"`{mark}` 必须恰好出现在一条请求里，实际 {holders}")
            others = [f"（{other}/3）" for other in (1, 2, 3) if other != share]
            assert not any(other in bodies[holders[0]] for other in others), (
                f"拿到 `{mark}` 的那条请求里不该有别的分片标记")
        world.end_turn()


def test_a_two_item_batch_reaches_the_real_entry_point(tmp_path):
    """不带 `shards` 的批量（2 项）也过真入口：两个 child、id 不同、各自拿到自己的活。"""
    def turns(gate: Gate):
        return [
            {"text": "", "toolCalls": [
                {"name": "task.spawn", "arguments": {
                    "shared": {"goal": "两份材料各自写出来"},
                    "tasks": [{"roleId": "executor", "task": "写材料 A"},
                              {"roleId": "executor", "task": "写材料 B"}],
                }},
                # 父回合停在闸门上：两项真的跑完之前它不会收尾。
                _hold(gate),
            ], "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
            {"text": "父回合收尾", "finishReason": "stop", "inputTokens": 1000,
             "outputTokens": 8},
        ]

    with _world(tmp_path, turns=turns, name="batch2") as world:
        world.start_turn()
        world.gate.wait_armed()
        (spawned,) = _tool_results_until(world, want=1, timeout=60.0)
        assert spawned.get("outcome") == "succeeded", spawned
        assert str(spawned.get("summary") or "") == "2 children are running", spawned

        listing = world.wait_children(
            lambda found: len(found.children) == 2 and all(
                c.phase not in ("spawned", "running", "queued") for c in found.children),
            timeout=60.0, what="两项批量的终态")
        children = list(listing.children)
        assert len({c.task_id for c in children}) == 2, [c.task_id for c in children]
        assert all(c.phase == "settled" for c in children), [c.phase for c in children]
        bodies = [json.dumps(body, ensure_ascii=False) for body in world.provider.requests()]
        assert len(bodies) == 2, f"两项各跑一轮：端点收到 {len(bodies)} 条请求"
        for job in ("写材料 A", "写材料 B"):
            holders = [index for index, body in enumerate(bodies) if job in body]
            assert len(holders) == 1, f"`{job}` 必须恰好出现在一条请求里，实际 {holders}"
        world.end_turn()


def test_a_batch_that_expands_past_four_is_refused_and_creates_nothing(tmp_path):
    """展平后 5 件：真链路在 `prepare` 就拒，**一个 child 都没创建**，一条模型请求都没发。"""
    def turns(gate: Gate):
        return [
            {"text": "", "toolCalls": [
                {"name": "task.spawn", "arguments": {
                    "shared": {"goal": "五份一起做"},
                    "tasks": [{"roleId": "executor", "task": "筛第 k 份用例", "shards": 3},
                              {"roleId": "executor", "task": "写材料 B", "shards": 2}],
                }},
                # 闸门按住父回合：读 task.list、数端点请求的这一刻回合确实还开着。
                _hold(gate),
            ], "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
            {"text": "父回合收尾", "finishReason": "stop", "inputTokens": 1000,
             "outputTokens": 8},
        ]

    with _world(tmp_path, turns=turns, name="batch5") as world:
        world.start_turn()
        world.gate.wait_armed()
        (refused,) = _tool_results_until(world, want=1, timeout=60.0)
        assert refused.get("outcome") == "not_started", refused
        assert refused.get("errorClass") == "invalid_input", refused
        summary = str(refused.get("summary") or "")
        assert "`shards` expands this batch to 5 children" in summary, summary
        assert "at most 4" in summary, summary

        listing = world.children()
        assert len(listing.children) == 0, (
            f"被拒的批量不许留下任何 child：{[(c.task_id, c.phase) for c in listing.children]}")
        assert world.provider.count() == 0, world.provider.requests()
        world.end_turn()


def test_a_real_settled_child_resumes_on_its_own_session_and_branch(tmp_path):
    """真续跑：同一个 child 会话/分支，第二道续跑被拒，端点只收到两轮请求（不双跑）。"""

    def holds_the_resume(body: dict) -> bool:
        # 只扣住续跑那一轮：第一轮（派活那次）照常回包，续跑被按在端点这里，
        # 第二枪因此**确定**撞上"still running"，不靠一秒的 sleep 赌它还没跑完。
        return RESUME_PROMPT in json.dumps(body, ensure_ascii=False)

    def turns(gate: Gate):
        return [
            {"text": "", "toolCalls": [{"name": "task.spawn", "arguments": {
                "roleId": "executor", "task": "筛第 k 份用例"}}],
             "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
            # 续跑要占父回合还开着的名额：父回合停在闸门上，用例做完才放行。
            {"text": "", "toolCalls": [_hold(gate)],
             "finishReason": "tool_use", "inputTokens": 950, "outputTokens": 10},
            {"text": "父回合收尾", "finishReason": "stop", "inputTokens": 1000,
             "outputTokens": 8},
        ]

    with _world(tmp_path, turns=turns, name="resume", hold=holds_the_resume) as world:
        world.start_turn()
        world.gate.wait_armed()
        listing = world.wait_children(
            lambda found: len(found.children) == 1 and
            found.children[0].phase not in ("spawned", "running", "queued"),
            timeout=60.0, what="角色 child 的终态")
        child = listing.children[0]
        assert child.role_id == "planner", child
        assert child.result_status == "committed", child.result
        before = world.read(child.task_id)
        assert before.child_identity is not None, "读不到 child 自己的 (session, branch)"
        assert world.provider.count() == 1, world.provider.requests()

        receipt = world.client.resume_child(
            world.identity, child.task_id, prompt=RESUME_PROMPT, turn_id=world.turn_id)
        assert receipt.task_id == child.task_id, receipt
        assert receipt.parent_turn_id == world.turn_id, receipt
        assert receipt.child_session_id == child.child_session_id, (
            f"续跑换了会话：{receipt.child_session_id} != {child.child_session_id}")
        assert receipt.status == "running" and not receipt.queued, receipt

        # 续跑那一轮真的在端点这里跑着（请求已到、回包还扣着），所以第二枪一定落在
        # "仍在跑"上；这是事件，不是"大概还没跑完"。
        world.provider.wait_held()

        with pytest.raises(HarnessRpcError) as refused:
            world.client.resume_child(world.identity, child.task_id, prompt="再来一次",
                                      turn_id=world.turn_id)
        error = refused.value
        assert error.code == -32602, (error.code, error.message)
        assert dict(error.data or {}).get("reason") == "not_resumable", error.data
        spoken = f"{dict(error.data or {}).get('detail') or ''} {error.message}"
        assert "still `running`" in spoken, error.message
        assert "internal" not in error.message.lower(), error.message

        # 放行续跑那一轮：它跑完才会出现 resultRevision 2。
        world.provider.release()
        resumed = world.wait_children(
            lambda found: found.children[0].phase not in ("spawned", "running", "queued")
            and found.children[0].result_revision >= 2,
            timeout=60.0, what="续跑那一轮的终态")
        after = world.read(child.task_id)
        assert after.child_identity == before.child_identity, (
            f"续跑换了会话/分支：{after.child_identity} != {before.child_identity}")
        assert after.child_session_id == child.child_session_id, after.child_session_id
        assert dict(after.result or {}).get("resultRevision") == 2, after.result
        assert dict(after.result or {}).get("requestsUsed") == 2, after.result
        # 不双跑：两轮各一条请求（第一轮一条、续跑一条），第三条就是有人在重复干活。
        assert world.provider.count() == 2, world.provider.requests()
        assert any(RESUME_PROMPT in json.dumps(body, ensure_ascii=False)
                   for body in world.provider.requests()), (
            "续跑的指令没有到引擎里：端点收到的请求里找不到它")
        assert resumed.children[0].task_id == child.task_id

        # 父回合结束之后再续：服务端拒绝，产品的已知-回合已结束那条路径给中文原因。
        world.end_turn()
        with pytest.raises(HarnessRpcError) as late:
            world.client.resume_child(world.identity, child.task_id, prompt="父回合之后",
                                      turn_id=world.turn_id)
        assert late.value.code == -32602, (late.value.code, late.value.message)
        assert dict(late.value.data or {}).get("reason") == "not_resumable", late.value.data
        assert "Nothing was started" in late.value.message
        known_over = task_resume.run(
            child.task_id, identity=world.identity, parent_turn=world.turn_id,
            live_turn="turn:this-one-is-gone", client=world.client,
            flight=task_resume.SingleFlight())
        assert known_over.refused is True, known_over
        assert known_over.note == task_resume.NO_LIVE_TURN_TEXT, known_over.note


def test_a_child_without_a_role_is_refused_and_translated(tmp_path):
    """无角色 child 的续跑：服务端明确拒绝（不是 internal_error、不是假成功），产品说中文。"""

    def turns(gate: Gate):
        return [
            # 同一回合里：派一个无角色的 child，再停在闸门上。鱼群关闭时无角色 spawn
            # 沿用旧行为（无角色、父回合的脚本 provider），child 的模型调用就是脚本里的
            # 下一轮（`PLAIN_ANSWER`）；放行之后父回合才拿收尾那一轮。
            {"text": "", "toolCalls": [
                {"name": "task.spawn", "arguments": {"task": "无角色的活"}},
                _hold(gate),
            ], "finishReason": "tool_use", "inputTokens": 900, "outputTokens": 30},
            {"text": PLAIN_ANSWER, "finishReason": "stop", "inputTokens": 960,
             "outputTokens": 9},
            {"text": "父回合收尾", "finishReason": "stop", "inputTokens": 1000,
             "outputTokens": 8},
        ]

    with _world(tmp_path, turns=turns, name="plain", school=False) as world:
        world.start_turn()
        world.gate.wait_armed()
        listing = world.wait_children(
            lambda found: len(found.children) == 1 and
            found.children[0].phase not in ("spawned", "running", "queued"),
            timeout=60.0, what="无角色 child 的终态")
        child = listing.children[0]
        assert child.role_id == "", child.role
        assert dict(child.result or {}).get("summary") == PLAIN_ANSWER, child.result

        with pytest.raises(HarnessRpcError) as refused:
            world.client.resume_child(world.identity, child.task_id, prompt="接着做",
                                      turn_id=world.turn_id)
        error = refused.value
        assert error.code == -32602, (error.code, error.message)
        data = dict(error.data or {})
        assert data.get("reason") == "not_resumable", data
        assert data.get("taskId") == child.task_id, data
        assert "no execution snapshot" in f"{data.get('detail')} {error.message}", data
        assert "internal" not in error.message.lower(), error.message

        outcome = task_resume.run(
            child.task_id, identity=world.identity, parent_turn=world.turn_id,
            live_turn=world.turn_id, client=world.client,
            flight=task_resume.SingleFlight())
        assert outcome.refused is True, outcome
        assert outcome.reason == "not_resumable", outcome
        assert "执行快照" in outcome.note, outcome.note
        assert "已继续" not in outcome.note, outcome.note
        # 服务端原话原样留着：用户追问时读到的必须是引擎说过的那句。
        assert error.message in outcome.detail, (outcome.detail, error.message)
        world.end_turn()


def _tool_results_until(world: World, *, want: int, timeout: float) -> list[dict]:
    """消费事件流直到攒够 `want` 条 `tool_result`（超时即失败）。"""
    seen: list[dict] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and len(seen) < want:
        try:
            item = world.client.next_event(timeout=1.0)
        except Exception:  # noqa: BLE001 - 事件还没来
            continue
        if str(getattr(item, "category", "")) == "tool_result":
            seen.append(dict(getattr(item, "payload", {}) or {}))
    assert len(seen) == want, f"只看到 {len(seen)} 条 tool_result：{seen}"
    return seen
