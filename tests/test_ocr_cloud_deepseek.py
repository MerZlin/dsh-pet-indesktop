# -*- coding: utf-8 -*-
"""DeepSeek 云端 OCR 档的硬约束（h0-W10-BACKEND ②）。

它补的是 `pet/assistant/image_degrade.py` 里 ``ocr_text`` 那一档**今天没有生产者**的洞
（H0-PROGRESS O5）。纪律与三条实测事实（`H0-DEEPSEEK-APP-API-PROBE` §2.3）：

1. **HTTP 200 + `error` 体**是这轮最容易踩的坑：把后缀改成 ``.png`` 的垃圾文件传上去，
   状态 200、body 是 ``{"error": {...not supported}}``。只看状态码的客户端会把它当成功，
   于是「模型读到了图里的字」这句话就变成假的。
2. **冷启动 23.8 秒、暖态 2.65 秒/页**，服务端总时长硬限 180 秒 ⇒ deadline 不许低于 180，
   首请求慢要**说出来**（用户需要知道不是卡死）。
3. provenance 必须写全：``basis=ocr_text`` / provider / page_count / 源 SHA / request_id。
   云端 OCR 的文本**永远不许**被写成 ``native_image``——那是「模型看过图」的唯一含义。

先红后绿：本文件先写，第一轮因 ``pet.assistant.ocr_cloud`` 不存在而整组红
（见 ``evidence/45/w10/red-python.txt``）。
"""

from __future__ import annotations

import hashlib
import json

import pytest

from pet.assistant import image_degrade, ocr_cloud


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"0" * 64
SOURCE_SHA = hashlib.sha256(PNG_BYTES).hexdigest()


def real_answer(*, pages: int = 1, request_id: str = "ocr-abc") -> bytes:
    """实测响应形状（§2.3）。"""
    body = {
        "id": request_id,
        "object": "ocr.result",
        "created": 1794761472,
        "purpose": ocr_cloud.PURPOSE_TEXT,
        "page_count": pages,
        "pages": [
            {"index": index, "text": f"DSPROBE page {index}", "finish_reason": "stop"}
            for index in range(pages)
        ],
        "usage": {"input_tokens": 113, "output_tokens": 26, "total_tokens": 139},
    }
    return json.dumps(body).encode("utf-8")


# ---------------------------------------------------------------- 开关与凭据


def test_availability_names_the_switch_and_the_key_separately() -> None:
    # 「用户没开」和「开了但没 Key」是两件事：前者要用户去打开，后者要用户去填值。
    assert ocr_cloud.availability(enabled=False, api_key="k") == ocr_cloud.DISABLED_CODE
    assert ocr_cloud.availability(enabled=True, api_key="") == ocr_cloud.MISSING_CREDENTIAL
    assert ocr_cloud.availability(enabled=True, api_key="k") == ""


def test_a_disabled_tier_refuses_before_anything_is_sent(monkeypatch) -> None:
    sent: list[int] = []

    def fake_post(*_args, **_kwargs):
        sent.append(1)
        return 200, real_answer()

    monkeypatch.setattr(ocr_cloud, "_post_ocr", fake_post)
    with pytest.raises(ocr_cloud.CloudOcrError) as caught:
        ocr_cloud.recognize(PNG_BYTES, filename="a.png", api_key="", enabled=False)
    assert caught.value.code == ocr_cloud.DISABLED_CODE
    assert sent == [], "关着的时候一个请求都不许发"


# ---------------------------------------------------------------- ① 200 + error 体


def test_a_200_with_an_error_body_is_a_failure_not_a_result(monkeypatch) -> None:
    body = json.dumps(
        {"error": {"message": "Failed to recognize the file: the file format is not supported"}}
    ).encode("utf-8")

    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (200, body))
    with pytest.raises(ocr_cloud.CloudOcrError) as caught:
        ocr_cloud.recognize(PNG_BYTES, filename="garbage.png", api_key="k", enabled=True)
    assert caught.value.code == ocr_cloud.ERROR_BODY_CODE
    assert "format" in str(caught.value), "服务端自己那句话要带给用户/模型"


def test_a_non_json_body_is_a_failure_not_empty_text(monkeypatch) -> None:
    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (200, b"<html>oops</html>"))
    with pytest.raises(ocr_cloud.CloudOcrError) as caught:
        ocr_cloud.recognize(PNG_BYTES, filename="a.png", api_key="k", enabled=True)
    assert caught.value.code == ocr_cloud.BAD_SHAPE_CODE


def test_an_http_error_is_reported_with_its_status(monkeypatch) -> None:
    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (400, b'{"error":"bad"}'))
    with pytest.raises(ocr_cloud.CloudOcrError) as caught:
        ocr_cloud.recognize(PNG_BYTES, filename="a.png", api_key="k", enabled=True)
    assert caught.value.code == ocr_cloud.HTTP_ERROR_CODE
    assert "400" in str(caught.value)


# ---------------------------------------------------------------- provenance


def test_a_real_answer_carries_the_full_provenance(monkeypatch) -> None:
    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (200, real_answer(pages=1)))
    result = ocr_cloud.recognize(PNG_BYTES, filename="a.png", api_key="k", enabled=True)
    assert result.basis == image_degrade.DEGRADE_OCR_TEXT
    assert result.provider == ocr_cloud.PROVIDER_ID
    assert result.page_count == 1
    assert result.source_sha256 == SOURCE_SHA
    assert result.request_id == "ocr-abc"
    assert result.text.strip() == "DSPROBE page 0"

    facts = ocr_cloud.provenance(result)
    assert facts == {
        "basis": "ocr_text",
        "provider": "deepseek.ocr",
        "pageCount": 1,
        "sourceSha256": SOURCE_SHA,
        "requestId": "ocr-abc",
        "purpose": ocr_cloud.PURPOSE_TEXT,
    }, facts


def test_provenance_never_claims_a_native_image(monkeypatch) -> None:
    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (200, real_answer()))
    result = ocr_cloud.recognize(PNG_BYTES, filename="a.png", api_key="k", enabled=True)
    facts = ocr_cloud.provenance(result)
    assert facts["basis"] != "native_image"
    assert image_degrade.is_native(facts["basis"]) is False
    assert image_degrade.is_degraded(facts["basis"]) is True


def test_multi_page_answers_join_pages_in_order(monkeypatch) -> None:
    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (200, real_answer(pages=2)))
    result = ocr_cloud.recognize(PNG_BYTES, filename="two.pdf", api_key="k", enabled=True)
    assert result.page_count == 2
    assert result.text.splitlines() == ["DSPROBE page 0", "DSPROBE page 1"]


# ---------------------------------------------------------------- ② deadline 与冷启动


def test_the_default_deadline_covers_the_service_hard_limit() -> None:
    # 服务端从上传开始算总时长 180s；deadline 比它短就是「我们自己先放弃」。
    assert ocr_cloud.DEFAULT_DEADLINE_S >= 180.0


def test_the_deadline_is_stated_when_it_is_hit(monkeypatch) -> None:
    def slow(*_a, **_k):
        raise TimeoutError("timed out")

    monkeypatch.setattr(ocr_cloud, "_post_ocr", slow)
    with pytest.raises(ocr_cloud.CloudOcrError) as caught:
        ocr_cloud.recognize(PNG_BYTES, filename="a.png", api_key="k", enabled=True)
    assert caught.value.code == ocr_cloud.TIMEOUT_CODE
    assert "180" in str(caught.value), str(caught.value)


def test_the_cold_start_is_announced_and_only_on_the_first_call() -> None:
    # 首次实测 23.8s（服务端冷），暖态 2.65s/页。冷启动那一次必须说出来，否则用户以为卡死。
    note = ocr_cloud.cold_start_note(first_call=True, elapsed_ms=24_000)
    assert "首次" in note or "冷" in note, note
    assert "24" in note, note
    assert ocr_cloud.cold_start_note(first_call=False, elapsed_ms=24_000) == ""
    assert ocr_cloud.cold_start_note(first_call=True, elapsed_ms=2_600) == ""


def test_a_multi_page_answer_states_the_page_count_it_is_billed_on(monkeypatch) -> None:
    monkeypatch.setattr(ocr_cloud, "_post_ocr", lambda *_a, **_k: (200, real_answer(pages=3)))
    result = ocr_cloud.recognize(PNG_BYTES, filename="a.pdf", api_key="k", enabled=True)
    note = ocr_cloud.provenance_note(result)
    assert "3" in note and "页" in note, note


# ---------------------------------------------------------------- ocr_text 的生产者


def test_without_the_cloud_tier_the_answer_is_todays_byte_for_byte() -> None:
    state, reason, facts = image_degrade.produce_ocr_text([("a.png", PNG_BYTES)])
    assert (state, reason) == image_degrade.fallback_fact()
    assert facts is None
    assert state != image_degrade.DEGRADE_OCR_TEXT, "关着的时候不许凭空产出 ocr_text"


def test_the_cloud_tier_is_the_producer_ocr_text_did_not_have() -> None:
    def reader(filename: str, data: bytes) -> ocr_cloud.OcrText:
        assert filename == "a.png" and data == PNG_BYTES
        return ocr_cloud.OcrText(
            text="DSPROBE",
            basis=image_degrade.DEGRADE_OCR_TEXT,
            provider=ocr_cloud.PROVIDER_ID,
            page_count=1,
            source_sha256=SOURCE_SHA,
            request_id="ocr-abc",
            purpose=ocr_cloud.PURPOSE_TEXT,
            elapsed_ms=2_650,
            note="",
        )

    state, reason, facts = image_degrade.produce_ocr_text(
        [("a.png", PNG_BYTES), ("a.png", PNG_BYTES)], ocr=reader
    )
    assert state == image_degrade.DEGRADE_OCR_TEXT
    assert facts["basis"] == "ocr_text" and facts["provider"] == "deepseek.ocr"
    sentence = image_degrade.degradation_sentence(state, 2, engine_note=reason)
    assert image_degrade.LABEL_OCR_TEXT in sentence
    assert "deepseek.ocr" in sentence, "来源要说出来：这是云端识别的文本"


def test_a_failed_cloud_read_degrades_honestly_instead_of_claiming_text() -> None:
    def reader(_filename: str, _data: bytes) -> ocr_cloud.OcrText:
        raise ocr_cloud.CloudOcrError(ocr_cloud.ERROR_BODY_CODE, "the file format is not supported")

    state, reason, facts = image_degrade.produce_ocr_text([("a.png", PNG_BYTES)], ocr=reader)
    assert state == image_degrade.DEGRADE_UNAVAILABLE
    assert facts is None
    assert "format" in reason, reason
    sentence = image_degrade.degradation_sentence(state, 1, engine_note=reason)
    assert image_degrade.LABEL_OCR_TEXT not in sentence
