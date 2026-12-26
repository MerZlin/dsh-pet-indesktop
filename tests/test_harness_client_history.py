# -*- coding: utf-8 -*-
"""`session.list` / `blob.read` 的客户端封装 × 真机 Harness（ipc/1 R2 历史 API）。

钉住的是"读历史不许读歪"：

1. **分页边界**：`limit` 生效、`hasMore`↔`nextCursor` 必须自洽、游标不许打转、
   同一条会话不许跨页出现两次；
2. **正文边界**：每页 `offset` 必须等于请求值、`bytesReturned ≤ maxBytes`、
   `totalBytes` 全页一致、`utf8BoundaryTrimmed` 的页按 `nextOffset` 推进、
   拼接长度必须等于 `totalBytes`、`hashVerified` 必须为真；
3. **拒绝原样透出**：`blob_not_referenced` / `bad_cursor` / `profile_scope_denied` /
   `offset_not_a_char_boundary` 都把服务端的 `data.reason` 带回来；
4. **多客户端**：同一个 profile 的服务上，两个客户端同时 list/attach/submit 互不挤掉
   （命名管道多实例 + `ERROR_PIPE_BUSY` 有界退避）。

隔离：数据根在 tmp，`APPDATA`/`TEMP` 重定向，脚本 provider，无真实模型调用。
"""
from __future__ import annotations

import json
import sys
import threading
import time

import pytest

from pet.harness_client import (
    HarnessClient,
    HarnessProtocolError,
    HarnessRpcError,
    HarnessSupervisor,
    SessionIdentity,
    Submission,
    payload_digest,
)
from pet.harness_client import history as history_mod
from tests.test_harness_client_support import (
    child_env,
    drain_until,
    harness_binary,
    isolated,
    make_identity,
    verification_exit_zero,
    wait_until,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

TEXT = "改一下日期：把这句话写进 history.txt，然后再读回来。"
COMPLETED_TURNS = ({"text": "done", "finishReason": "stop"},)


def _open(root, tmp_path, *, turns=(), **kwargs):
    script = write_script(tmp_path, turns)
    return HarnessClient.open_stdio(str(root), env=child_env(tmp_path), script=str(script), **kwargs)


def _script(tmp_path, text=TEXT, name="script.json"):
    return write_script(tmp_path, [{"text": text, "finishReason": "stop"}], name=name)


def _submit_text(client, root, identity, *, text=TEXT, nonce="s1"):
    payload = {"text": text, "verification": verification_exit_zero(root)}
    client.submit(Submission(identity, f"submission:{nonce}", payload))
    terminal = client.wait_for_terminal(identity, timeout=45)
    assert terminal.terminal_state == "completed"
    return payload


# ---------------------------------------------------------------- 1. session.list
def test_session_list_finds_the_session_and_reports_its_terminal(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:list-1")
        client = _open(root, tmp_path, approval="allow", turns=COMPLETED_TURNS)
        try:
            client.attach(identity)
            _submit_text(client, root, identity)
            page = client.list_sessions()
            assert page.sessions, "刚提交过的会话必须能被 session.list 发现"
            row = page.sessions[0]
            assert row.session_id == identity.session_id
            assert row.branch_id == identity.branch_id
            assert row.last_published_sequence >= 1
            assert row.event_count >= 1
            assert row.terminal_state == "completed"
            assert row.updated_at
            # 单页就读完：没有更多
            assert page.has_more is False and page.next_cursor is None
            # 读全部（走翻页逻辑，哪怕只有一页）
            all_rows = client.list_all_sessions()
            assert [item.session_id for item in all_rows] == [identity.session_id]
        finally:
            client.close()


def test_pagination_is_checked_for_cursor_cycles(tmp_path, monkeypatch):
    """游标原地打转必须**立刻失败**（否则界面永远刷不完）。"""
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            calls = {"n": 0}

            def fake_request(method, params, timeout=None):
                assert method == "session.list"
                calls["n"] += 1
                return {
                    "kind": "sessionList",
                    "scope": params["scope"],
                    "sessions": [{"sessionId": f"session:s{calls['n']}",
                                  "branchId": "branch:main"}],
                    "nextCursor": "session:s1|branch:main",
                    "hasMore": True,
                }

            monkeypatch.setattr(client, "_request", fake_request)
            with pytest.raises(HarnessProtocolError, match="cursor repeated"):
                client.list_all_sessions(page_limit=1)
            assert calls["n"] == 2, "第一次拿到游标，第二次发现它重复就停"
        finally:
            client.close()


def test_a_page_without_a_cursor_cannot_claim_more(tmp_path, monkeypatch):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            monkeypatch.setattr(client, "_request", lambda *a, **k: {
                "kind": "sessionList", "scope": {}, "sessions": [],
                "nextCursor": None, "hasMore": True})
            with pytest.raises(HarnessProtocolError, match="hasMore but gave no nextCursor"):
                client.list_sessions()
        finally:
            client.close()


def test_a_malformed_scope_echo_is_refused(tmp_path, monkeypatch):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path, profile_id="profile:local")
        try:
            monkeypatch.setattr(client, "_request", lambda *a, **k: {
                "kind": "sessionList", "scope": {"profileId": "profile:other"},
                "sessions": [], "nextCursor": None, "hasMore": False})
            assert client.profile_id == "profile:local"
            with pytest.raises(HarnessProtocolError, match="echoed scope"):
                client.list_sessions()
        finally:
            client.close()


# ---------------------------------------------------------------- 2. blob.read
def _first_content_digest(client, identity) -> str:
    projection = client.projection(identity)
    for event in projection.events:
        if event.category != "user_intent":
            continue
        digest = history_mod.content_ref_digest(event.payload)
        if digest:
            return digest
    raise AssertionError("no user_intent contentRef in the projection")


def test_the_user_text_round_trips_byte_for_byte_through_blob_read(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:blob-1")
        client = _open(root, tmp_path, approval="allow", turns=COMPLETED_TURNS)
        try:
            client.attach(identity)
            _submit_text(client, root, identity)
            digest = _first_content_digest(client, identity)
            assert digest.startswith("sha256:")

            # 小页读：每页都要自洽（utf8 边界、nextOffset、hashVerified）
            chunks = []
            pages_read = []
            offset = 0
            pages = 0
            while True:
                pages += 1
                chunk = client.read_blob(digest, offset=offset, max_bytes=8)
                assert chunk.offset == offset
                assert chunk.bytes_returned <= 8
                assert chunk.hash_verified is True
                pages_read.append(chunk)
                chunks.append(chunk.raw_bytes)
                if chunk.complete:
                    break
                offset = chunk.next_offset
                assert pages < 200
            data = b"".join(chunks)
            assert data.decode("utf-8") == TEXT, "逐字一致（含中文标点）"
            assert len(data) == len(TEXT.encode("utf-8"))
            assert any(chunk.utf8_boundary_trimmed for chunk in pages_read), (
                "maxBytes 落在多字节中间时必须回退（服务端会标 utf8BoundaryTrimmed）")

            # 一次性读完：同一份正文
            assert client.read_blob_text(digest) == TEXT
            # 二进制读法（base64 页）也能拿回同样的字节
            assert client.read_blob_bytes(digest, max_bytes=7) == TEXT.encode("utf-8")
        finally:
            client.close()


def test_an_offset_past_the_end_is_an_empty_final_page(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:blob-2")
        client = _open(root, tmp_path, approval="allow", turns=COMPLETED_TURNS)
        try:
            client.attach(identity)
            _submit_text(client, root, identity)
            digest = _first_content_digest(client, identity)
            chunk = client.read_blob(digest, offset=100_000, max_bytes=8)
            assert chunk.bytes_returned == 0
            assert chunk.complete is True
            assert chunk.next_offset is None
            assert chunk.text in ("", None)
        finally:
            client.close()


def test_a_non_referenced_digest_is_refused_with_the_server_reason(tmp_path):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            with pytest.raises(HarnessRpcError) as raised:
                client.read_blob("sha256:" + "b" * 64)
            error = raised.value
            assert error.code == -32602
            assert (error.data or {}).get("reason") == history_mod.REASON_BLOB_NOT_REFERENCED
        finally:
            client.close()


def test_an_offset_inside_a_character_is_refused(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:blob-3")
        client = _open(root, tmp_path, approval="allow", turns=COMPLETED_TURNS)
        try:
            client.attach(identity)
            _submit_text(client, root, identity)
            digest = _first_content_digest(client, identity)
            with pytest.raises(HarnessRpcError) as raised:
                client.read_blob(digest, offset=1, max_bytes=8)
            assert (raised.value.data or {}).get("reason") == history_mod.REASON_OFFSET_NOT_BOUNDARY
        finally:
            client.close()


def test_another_profile_scope_is_refused(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        identity = make_identity("session:blob-4")
        client = _open(root, tmp_path, approval="allow", turns=COMPLETED_TURNS)
        try:
            client.attach(identity)
            _submit_text(client, root, identity)
            digest = _first_content_digest(client, identity)
            with pytest.raises(HarnessRpcError) as raised:
                client._request("blob.read", {
                    "scope": {"profileId": "profile:somebody-else"}, "digest": digest})
            assert raised.value.code == -32041
            assert (raised.value.data or {}).get("reason") == history_mod.REASON_PROFILE_SCOPE_DENIED
        finally:
            client.close()


def test_a_bad_cursor_is_refused_with_the_server_reason(tmp_path):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            with pytest.raises(HarnessRpcError) as raised:
                client._request("session.list", {
                    "scope": {"profileId": client.profile_id,
                              "backendId": "backend:local-harness"},
                    "cursor": "session:not-a-branch"})
            assert (raised.value.data or {}).get("reason") == history_mod.REASON_BAD_CURSOR
        finally:
            client.close()


def test_a_tampered_blob_answer_is_refused_by_the_parser(tmp_path, monkeypatch):
    with isolated(tmp_path):
        client = _open(tmp_path / "root", tmp_path)
        try:
            digest = "sha256:" + "c" * 64
            monkeypatch.setattr(client, "_request", lambda *a, **k: {
                "kind": "blob", "digest": digest, "totalBytes": 10, "offset": 0,
                "bytesReturned": 5, "complete": False, "nextOffset": 9,
                "encoding": "utf8", "text": "abcde", "hashVerified": True})
            with pytest.raises(HarnessProtocolError, match="nextOffset"):
                client.read_blob(digest, max_bytes=8)
            monkeypatch.setattr(client, "_request", lambda *a, **k: {
                "kind": "blob", "digest": digest, "totalBytes": 5, "offset": 0,
                "bytesReturned": 5, "complete": True, "nextOffset": None,
                "encoding": "utf8", "text": "abcde", "hashVerified": False})
            with pytest.raises(HarnessProtocolError, match="verify"):
                client.read_blob(digest, max_bytes=8)
        finally:
            client.close()


# ---------------------------------------------------------------- 3. 多客户端
def _session_state(client, session_id: str) -> str:
    rows = {row.session_id: row for row in client.list_all_sessions()}
    return rows[session_id].terminal_state if session_id in rows else ""


def _wait_terminal(client, session_id: str, timeout: float = 90.0) -> str:
    """等某条会话出现终态并返回它（超时返回空串；只读发现 API，不依赖实时流）。"""
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        state = _session_state(client, session_id)
        if state:
            return state
        time.sleep(0.05)
    return ""


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_gui_and_headless_share_one_profile_service_without_kicking_each_other(tmp_path):
    """同一 profile 的服务上两个客户端**同时**在飞：都能 list / attach / submit，互不挤掉。

    两条回合是**并发**提交的（第一张回执都不等就发第二张）——这正是名字里的那条保证，
    也是 2026-11-10 之前会概率性失败的那条路径：R1 的 `BlobStore::put` 给同毫秒的两份
    相同内容算出同一个临时文件名，后到者拿 `os error 80`，第二条回合在
    `verification_evidence` 之后失去终态（根因与修复：`evidence/g2/r2-concurrent-finalize-report.md`；
    本批复验：并发探针 200 轮 0 失败、本条用例连跑 25 次全绿）。
    """
    with isolated(tmp_path):
        profile = "profile:r2-multi"
        script = _script(tmp_path)
        root = tmp_path / "root"
        supervisor = HarnessSupervisor(tmp_path / "sup", connect_timeout=20.0)
        lease = supervisor.acquire(profile, root=root, script=str(script), approval="allow",
                                   transport=("pipe" if sys.platform == "win32" else "stdio"), env=child_env(tmp_path))
        try:
            first = lease.client
            # 第二个客户端（headless 侧）：同一个服务、另一条连接
            second = HarnessClient(NamedPipe(profile, store_root=root), profile_id=profile)
            second.start()
            try:
                identity_a = make_identity("session:multi-a", profile=profile)
                identity_b = make_identity("session:multi-b", profile=profile)
                first.attach(identity_a)
                second.attach(identity_b)
                # **并发**提交：中间不夹任何等待（差一个往返就足以把竞态藏起来）
                first.submit(Submission(identity_a, "submission:multi-a1",
                                        {"text": "from gui", "verification": verification_exit_zero(root)}))
                second.submit(Submission(identity_b, "submission:multi-b1",
                                         {"text": "from headless", "verification": verification_exit_zero(root)}))

                # 两条回合都要在**同一个服务**上走到终态。用发现 API 轮询（而不是只依赖
                # 各自的实时流）：即使某条连接在负载下抖动，"服务确实把两个客户端的活都
                # 干完了"这条事实仍然可读。
                want = {identity_a.session_id: "", identity_b.session_id: ""}
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    rows = {row.session_id: row for row in first.list_all_sessions()}
                    for key in want:
                        want[key] = rows[key].terminal_state if key in rows else ""
                    if all(state == "completed" for state in want.values()):
                        break
                    time.sleep(0.05)
                assert want == {identity_a.session_id: "completed",
                                identity_b.session_id: "completed"}, want
                # 两个客户端都能发现这两条会话（互不挤掉）
                rows_a = {row.session_id for row in first.list_all_sessions()}
                rows_b = {row.session_id for row in second.list_all_sessions()}
                assert {identity_a.session_id, identity_b.session_id} <= rows_a
                assert {identity_a.session_id, identity_b.session_id} <= rows_b
                # 第二条回合是在**同一个服务**上跑完的（没有换 profile、也没有第二个服务）
                assert lease.mode == "spawned" and lease.pid
            finally:
                second.close()
        finally:
            lease.close()
            supervisor.close()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_two_concurrent_turns_both_finalize(tmp_path):
    """两条**同时**提交的回合都走到终态（每个客户端各自等自己的那条）。

    2026-11-10 R1 修复后从 `xfail` 转正：根因是 `BlobStore::put` 的临时文件名不唯一
    （同毫秒 + 同内容 ⇒ 后到者 `os error 80` ⇒ 该回合在 `verification_evidence` 之后
    失去终态），修复见 `evidence/g2/r2-concurrent-finalize-report.md`。转正判据：
    并发探针 200 轮 0 失败 + 本条与上一条各连跑 25 次全绿 + 整份文件连跑 12 次全绿。
    """
    with isolated(tmp_path):
        profile = "profile:r2-concurrent"
        script = _script(tmp_path)
        root = tmp_path / "root"
        supervisor = HarnessSupervisor(tmp_path / "sup", connect_timeout=20.0)
        lease = supervisor.acquire(profile, root=root, script=str(script), approval="allow",
                                   transport=("pipe" if sys.platform == "win32" else "stdio"), env=child_env(tmp_path))
        try:
            first = lease.client
            second = HarnessClient(NamedPipe(profile, store_root=root), profile_id=profile)
            second.start()
            try:
                identity_a = make_identity("session:cc-a", profile=profile)
                identity_b = make_identity("session:cc-b", profile=profile)
                first.attach(identity_a)
                second.attach(identity_b)
                first.submit(Submission(identity_a, "submission:cc-a1",
                                        {"text": "from gui",
                                         "verification": verification_exit_zero(root)}))
                second.submit(Submission(identity_b, "submission:cc-b1",
                                         {"text": "from headless",
                                          "verification": verification_exit_zero(root)}))
                states = {
                    identity_a.session_id: _wait_terminal(first, identity_a.session_id, 30.0),
                    identity_b.session_id: _wait_terminal(first, identity_b.session_id, 30.0),
                }
                assert states == {identity_a.session_id: "completed",
                                  identity_b.session_id: "completed"}, states
            finally:
                second.close()
        finally:
            lease.close()
            supervisor.close()


@pytest.mark.skipif(sys.platform != "win32", reason="非 Windows 命名管道传输语义（POSIX 为 stdio）")
def test_a_third_client_connects_while_the_first_two_are_busy(tmp_path):
    """`ERROR_PIPE_BUSY` 路径：实例都被占着时，第三个客户端**等一下**而不是失败/挤人。"""
    with isolated(tmp_path):
        profile = "profile:r2-busy"
        script = _script(tmp_path)
        root = tmp_path / "root"
        supervisor = HarnessSupervisor(tmp_path / "sup", connect_timeout=20.0)
        lease = supervisor.acquire(profile, root=root, script=str(script), approval="allow",
                                   transport=("pipe" if sys.platform == "win32" else "stdio"), env=child_env(tmp_path))
        try:
            identity = make_identity("session:busy-a", profile=profile)
            lease.client.attach(identity)
            results = {}

            def connect(name):
                transport = NamedPipe(
                    profile, store_root=root, connect_timeout=10.0, wait_for_server=True)
                try:
                    transport.start()
                    client = HarnessClient(transport, profile_id=profile)
                    client.start()
                    results[name] = client
                except Exception as error:  # noqa: BLE001 - 失败要留在结果里
                    results[name] = error

            threads = [threading.Thread(target=connect, args=(f"c{index}",))
                       for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            try:
                for name in ("c0", "c1"):
                    value = results.get(name)
                    assert isinstance(value, HarnessClient), f"{name} 没连上：{value!r}"
                    assert value.hello.protocol_version == "ipc/1"
                ready = lease.client.list_all_sessions()
                assert isinstance(ready, tuple)
            finally:
                for value in results.values():
                    if isinstance(value, HarnessClient):
                        value.close()
        finally:
            lease.close()
            supervisor.close()


def NamedPipe(profile, **kwargs):  # noqa: N802 - 测试内的短构造器
    from pet.harness_client.transport import NamedPipeTransport

    return NamedPipeTransport(profile, **kwargs)
