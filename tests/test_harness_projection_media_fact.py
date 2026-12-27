# -*- coding: utf-8 -*-
"""图片事实进投影（N03）：`payloadToolResult.media[]` 的缩放记录必须到得了界面。

契约侧的事实链是两批接起来的——W5a 给 `media` 两个摘要（文件本身 / 将随 image
part 发出去的字节），W21 又给了 `wireWidth`/`wireHeight` 与 `reencode`（文件自己的
类型/字节/像素、副本的发送尺寸、JPEG 质量、透明是否被压平到白底）。**契约有、投影
没有**，于是界面上"模型看到的不是原文件"这件事根本不存在：用户只看到"读了一张图"，
不知道它被缩过、被换过格式、被压平过透明。这正是 4.5 里"事实有字段、用户看不见"
的那类缺陷（N03 出口）。

本文件只钉四件事，都是**可机器判定的**：

1. 副本必须说出来：原图尺寸 → 发送尺寸、有质量就报质量、压平过透明就说压平过；
2. 原字节发送时不许谎称缩放（没有 `reencode` 就是没有，不写"未缩放"这种空话）；
3. 没读图片时不许编一句图片事实；
4. 行内（`step_detail`）与展开（`card()["detail"]`）两个面都要有，且同源。

样本形状按 `contracts/events.schema.json` 的 `payloadToolResult.media[]` 写死在这里，
不读 Harness 仓库：产品测试不能依赖另一个仓库的路径存在。
"""

from __future__ import annotations

import pytest

from pet.assistant import harness_projection as proj

IDENTITY = {
    "profileId": "profile:p1",
    "instanceId": "instance:i1",
    "instanceEpoch": 7,
    "backendId": "backend:local-harness",
    "sessionId": "session:s1",
    "branchId": "branch:b1",
    "turnId": "turn:t1",
}

FILE_SHA = "sha256:" + "1" * 64
WIRE_SHA = "sha256:" + "2" * 64


def durable(category, payload, sequence):
    return {
        "eventId": f"event:e{sequence}-{category}",
        "schemaVersion": "g1-events-v1",
        "category": category,
        "identity": dict(IDENTITY),
        "sequence": sequence,
        "watermark": {"stage": "published"},
        "recordedAt": "2026-02-01T10:00:03Z",
        "payload": payload,
    }


def tool_call(sequence, operation_id, name="fs.read", target="C:/ws/shot.png"):
    return durable("tool_call", {
        "operationId": operation_id,
        "toolName": name,
        "toolImplementationVersion": "1.0.0",
        "argumentsDigest": "sha256:" + "a" * 64,
        "effectClass": "read",
        "target": {"targetKind": "file", "normalizedTarget": target},
    }, sequence)


def tool_result(sequence, operation_id, **over):
    payload = {
        "operationId": operation_id,
        "outcome": "succeeded",
        "pairState": "paired",
    }
    payload.update(over)
    return durable("tool_result", payload, sequence)


def project(*events):
    projection = proj.HarnessProjection()
    for event in events:
        projection.apply(event)
    return projection.snapshot()


#: 2400×900 PNG 被缩到 2048×768 并转成 JPEG q85，透明被压平到白底（W21 的现场）。
SCALED_FACT = {
    "kind": "image",
    "source": "C:/ws/shot.png",
    "mime": "image/jpeg",
    "sha256": FILE_SHA,
    "bytes": 91234,
    "wireSha256": WIRE_SHA,
    "wireBytes": 40112,
    "wireWidth": 2048,
    "wireHeight": 768,
    "reencode": {
        "sourceMime": "image/png",
        "sourceBytes": 91234,
        "sourceSha256": FILE_SHA,
        "sourceWidth": 2400,
        "sourceHeight": 900,
        "sentWidth": 2048,
        "sentHeight": 768,
        "jpegQuality": 85,
        "alphaFlattened": True,
    },
    "visionBasis": "native_image",
}

#: 全程没花钱的现场：文件自己的字节就是随 image part 发出去的字节，没有 reencode。
AS_IS_FACT = {
    "kind": "image",
    "source": "C:/ws/icon.png",
    "mime": "image/png",
    "sha256": FILE_SHA,
    "bytes": 4211,
    "wireSha256": FILE_SHA,
    "wireBytes": 4211,
    "wireWidth": 512,
    "wireHeight": 512,
    "visionBasis": "native_image",
}


def test_a_scaled_picture_says_exactly_what_was_sent():
    snap = project(
        tool_call(1, "operation:o1"),
        tool_result(2, "operation:o1", media=[SCALED_FACT]),
    )
    row = snap.tools[0]
    assert len(row.media) == 1, row.media
    fact = row.media[0]
    # 副本的判据是 reencode 的存在，不是另存的布尔旗标。
    assert fact.is_copy is True
    text = fact.scale_text
    # 原图 → 发送，两个尺寸都要在；质量与压平是"代价"，有就说。
    assert "2400×900" in text and "2048×768" in text, text
    assert "85" in text, text
    assert "压平" in text, text
    # 行内一行就能看出这是副本——用户不必展开。
    assert "副本" in row.step_detail, row.step_detail
    # 展开明细里逐张一行，且带上"文件本身 → 发送"的字节对照。
    detail = row.card()["detail"]
    assert "图片：" in detail, detail
    assert "91234" in detail and "40112" in detail, detail
    # 结构化卡片也带机器事实，界面不必去解析中文。
    media = row.card()["media"]
    assert media[0]["wire_width"] == 2048 and media[0]["wire_height"] == 768
    assert media[0]["source_width"] == 2400 and media[0]["sent_width"] == 2048
    assert media[0]["jpeg_quality"] == 85 and media[0]["alpha_flattened"] is True
    assert media[0]["is_copy"] is True


def test_a_picture_sent_as_its_own_bytes_claims_no_scaling():
    snap = project(
        tool_call(1, "operation:o2", target="C:/ws/icon.png"),
        tool_result(2, "operation:o2", media=[AS_IS_FACT]),
    )
    row = snap.tools[0]
    fact = row.media[0]
    assert fact.is_copy is False
    # 没有缩放就不许编"未缩放/1:1"这类话，只报实际尺寸。
    assert fact.scale_text == ""
    assert "副本" not in row.step_detail, row.step_detail
    detail = row.card()["detail"]
    assert "图片：" in detail, detail
    assert "512×512" in detail, detail
    assert "原字节" in detail, detail
    assert row.card()["media"][0]["jpeg_quality"] is None


def test_a_result_without_pictures_invents_nothing():
    snap = project(
        tool_call(1, "operation:o3", name="fs.read", target="C:/ws/a.txt"),
        tool_result(2, "operation:o3", summary="读完了"),
    )
    row = snap.tools[0]
    assert row.media == ()
    assert row.media_text == ""
    assert "图片" not in row.step_detail, row.step_detail
    assert "图片" not in row.card()["detail"], row.card()["detail"]
    assert row.card()["media"] == []


def test_a_measured_size_can_be_absent_without_breaking_the_row():
    """W21 说了 `wireWidth` 可以缺席（头里没写尺寸且没解码）：缺值不是错误，是事实。"""
    fact = dict(AS_IS_FACT)
    fact.pop("wireWidth")
    fact.pop("wireHeight")
    snap = project(
        tool_call(1, "operation:o4", target="C:/ws/icon.png"),
        tool_result(2, "operation:o4", media=[fact]),
    )
    row = snap.tools[0]
    assert row.media[0].wire_width is None
    assert row.media[0].wire_height is None
    assert "image/png" in row.card()["detail"], row.card()["detail"]


#: W21 的真实量级：8000×8000 PNG（2.96 MB）缩到 1568×1568 JPEG q85 再发（398 KB）。
BIG_COPY_FACT = {
    "kind": "image",
    "source": "C:/ws/huge.png",
    "mime": "image/jpeg",
    "sha256": FILE_SHA,
    "bytes": 3_103_000,
    "wireSha256": WIRE_SHA,
    "wireBytes": 407_552,
    "wireWidth": 1568,
    "wireHeight": 1568,
    "reencode": {
        "sourceMime": "image/png",
        "sourceBytes": 3_103_000,
        "sourceSha256": FILE_SHA,
        "sourceWidth": 8000,
        "sourceHeight": 8000,
        "sentWidth": 1568,
        "sentHeight": 1568,
        "jpegQuality": 85,
        "alphaFlattened": False,
    },
    "visionBasis": "native_image",
}

#: 一张都没送出去：`visionBasis: none` + 理由（模型只收到点名路径的占位）。
NOT_SENT_FACT = {
    "kind": "image",
    "source": "C:/ws/huge.png",
    "mime": "image/png",
    "sha256": FILE_SHA,
    "bytes": 12_000_000,
    "visionBasis": "none",
    "reason": "the picture is 8000x8000, over the 2048 edge one image part may carry",
}


def test_the_row_says_the_shrink_in_the_units_a_person_reads():
    """行内一句人话：把 A 缩放成 B 再发，字节数用 KB/MB（`407552 字节`要用户自己换算）。"""
    snap = project(
        tool_call(1, "operation:o5", target="C:/ws/huge.png"),
        tool_result(2, "operation:o5", media=[BIG_COPY_FACT]),
    )
    row = snap.tools[0]
    clause = row.step_detail
    assert "8000×8000" in clause and "1568×1568" in clause, clause
    assert "398 KB" in clause, clause
    assert "2.96 MB" in clause, clause
    # 人话不替代精确值：裸字节仍在展开明细里。
    assert "407552" in row.card()["detail"], row.card()["detail"]
    assert "3103000" in row.card()["detail"], row.card()["detail"]


def test_a_picture_that_never_travelled_is_not_described_as_scaled():
    """`visionBasis: none` = 图片没进模型：不许说成"发了副本"，也不许说成"没缩放"。"""
    snap = project(
        tool_call(1, "operation:o6", target="C:/ws/huge.png"),
        tool_result(2, "operation:o6", media=[NOT_SENT_FACT]),
    )
    row = snap.tools[0]
    clause = row.step_detail
    assert "没送进模型" in clause, clause
    assert "缩放" not in clause, clause
    assert "副本" not in clause, clause
    detail = row.card()["detail"]
    assert "没送进模型" in detail, detail
    # 理由原文要读到（后端说了是哪个上限），不许换一句自己编的。
    assert "2048" in detail, detail
    assert row.card()["media"][0]["vision_basis"] == "none"


def test_an_unmeasured_size_is_not_reported_as_no_scaling():
    """缺 `wireWidth` 是"没量过"，与"没缩放"是两句话：前者不许被说成后者。"""
    fact = dict(AS_IS_FACT)
    fact.pop("wireWidth")
    fact.pop("wireHeight")
    snap = project(
        tool_call(1, "operation:o7", target="C:/ws/icon.png"),
        tool_result(2, "operation:o7", media=[fact]),
    )
    row = snap.tools[0]
    assert "没量过" in row.step_detail, row.step_detail
    assert "未缩放" not in row.step_detail, row.step_detail
    assert "1:1" not in row.step_detail, row.step_detail
    assert "0×0" not in row.step_detail, row.step_detail


def test_a_copy_without_a_measured_sent_size_never_prints_zero_pixels():
    """副本缺 `sentWidth/sentHeight` 时不许印出 `0×0`（那是"量到 0 像素"的假事实）。"""
    fact = dict(SCALED_FACT)
    reencode = dict(fact["reencode"])
    reencode.pop("sentWidth")
    reencode.pop("sentHeight")
    fact["reencode"] = reencode
    snap = project(
        tool_call(1, "operation:o8", target="C:/ws/shot.png"),
        tool_result(2, "operation:o8", media=[fact]),
    )
    row = snap.tools[0]
    assert "0×0" not in row.step_detail, row.step_detail
    assert "0×0" not in row.media_text, row.media_text
    detail = row.card()["detail"]
    assert "0×0" not in detail, detail
    assert "没量过" in detail, detail
