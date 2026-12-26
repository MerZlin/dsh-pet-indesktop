# -*- coding: utf-8 -*-
"""图片**没有被当成原生图片送出**时的那件事，以及它怎么被说出来（H0-W5b①）。

## 这条模块为什么存在

B12/F14（中段读图）在 Harness 侧落地时留下一个洞，W3A 的 §③-2 写得很清楚：**OCR
降级没有实现**。当时做对的是"闭集 + 断言"——`vision_basis` 只有 `native_image`，
非 native 的一律变不成 image part，谁也不能冒充"模型看过图"。但**降级这件事本身**
在用户侧没有任何一句话：模型没收到图时，屏上只会说"图片没有发给模型"，读不出
"那是转成文字了（OCR 文本，不是原生视觉）"还是"这个版本压根没有转文字这条路"。

三种事实的下一步动作完全不同：

* **转成文字了**（`ocr_text`）：模型看到的是文字，所以"图里的字"它可能答得上来，
  "图长什么样"它答不上来；
* **识别跑了但没读到字**（`empty_text`）：模型只拿到文件路径；这不是"没有 OCR 能力"，
  而是这一批图里确实没有可读文字；
* **没有这条路**（`unavailable` / `not_wired`）：模型什么都没有，只有工作区里的
  文件路径。用户必须自己把关键内容贴进正文，或者换一个能看图的模型。

所以这里把三件事分开：

1. **闭集**（`DEGRADE_*`）：`native_image` 是唯一的"模型真的拿到了图"；
2. **唯一那句话**（:func:`degradation_sentence`）：每种降级各说各的，其中
   `ocr_text` 必须逐字带上 :data:`LABEL_OCR_TEXT`，`unavailable` / `not_wired`
   必须说清"没有 OCR"与"这条路不会自动转写"的区别；
3. **真实探针**（:func:`ocr_availability`）：可用与否来自本机的模型目录事实，
   不是"参数在不在"（F04 修的就是这种判据）。

## 本版的事实（2026-12-10 复核，不许含糊）

* **默认助手（面板）这条发送路径有生产者**：`harness_lane` 在图片**没有**以原生
  视觉送出时（`image_input_declared` 不是 ``True``），在准备附件的那条 worker 线程上
  跑一次本机 RapidOCR（`pet/assistant/image_ocr.py`），把识别出来的文字放进本轮
  正文，所以 `ocr_text` 现在真的会产出。它**不**在 UI 线程上跑，也**不**改能力声明：
  图片依旧没有以原生视觉送出，这句话一个字都不许含糊。
* **headless 这条路径没有生产者**：`pet/agent_headless.py` 的 Qt-free 契约不许
  import PySide6，所以它只按探针说 `not_wired` / `unavailable`，不假称转写过。
* **云端可选档（`pet/assistant/ocr_cloud.py`）没有生产接线**：整个 `pet/` 里没有一处
  调用 `ocr_cloud.recognize`。它是一份可用但未接上的能力（设置里也没有开关），
  所以它**不是** `ocr_text` 的来源；谁要说"云端识别在跑"，先给出调用点。
"""

from __future__ import annotations

#: 模型真的收到了图片本体（唯一一种"看过图"）。
DEGRADE_NATIVE = "native_image"
#: 模型收到的是从图片里识别出来的文字：**不是原生视觉**。
DEGRADE_OCR_TEXT = "ocr_text"
#: 本地识别跑过了，但这一批图里没有读到文字（不是"没有 OCR 能力"）。
DEGRADE_EMPTY_TEXT = "empty_text"
#: 这张图既没以原生视觉送出，本机也没有可用的本地 OCR。
DEGRADE_UNAVAILABLE = "unavailable"
#: 本机有本地 OCR，但这条路径不会自动把图转成文字。
DEGRADE_NOT_WIRED = "not_wired"

#: 闭集：除 `DEGRADE_NATIVE` 之外的一切都**不是**原生视觉。
DEGRADED_STATES = frozenset({
    DEGRADE_OCR_TEXT, DEGRADE_EMPTY_TEXT, DEGRADE_UNAVAILABLE, DEGRADE_NOT_WIRED,
})

#: "这是 OCR 文本、不是原生视觉"那句话的**唯一**写法（用户与模型两侧共用一份）。
LABEL_OCR_TEXT = "【OCR 文本，不是原生视觉】"


def is_native(state) -> bool:
    """这个状态是不是"模型真的拿到了图片"（不认识的值一律 ``False``，不猜）。"""
    return str(state or "") == DEGRADE_NATIVE


def is_degraded(state) -> bool:
    """是不是一个**降级**状态（闭集内、且不是原生视觉）。"""
    return str(state or "") in DEGRADED_STATES


def ocr_availability() -> tuple[bool, str]:
    """本机有没有可用的本地 OCR → ``(可用, 不可用的人话原因)``。

    判据是**模型文件在不在**（`ocr_models.model_problem`，随包分发的那一份）。刻意
    不查已安装 wheel 的模型目录：那条回退要把 rapidocr 拖进宿主进程，为一次路径探测
    付这份导入成本不值得，而且它只存在于开发机。检查本身失败也算不可用（fail-closed）。
    """
    try:
        from ..screen_capture import ocr_models
    except Exception as error:  # noqa: BLE001 - 模块缺失就是一种"不可用"
        return False, f"本地 OCR 模块不可用（{type(error).__name__}：{error}）"
    try:
        problem = str(ocr_models.model_problem() or "").strip()
    except Exception as error:  # noqa: BLE001 - 探针自己炸了也按不可用处理
        return False, f"本地 OCR 模型检查失败（{type(error).__name__}：{error}）"
    return (False, problem) if problem else (True, "")


def fallback_state(*, used: str = "") -> str:
    """这一轮图片降级的**真实**状态。

    `used` 是"这一轮真的跑过降级"的调用方给的证据（本版没有这样的调用方）；没给就
    按探针回答：本机没有 OCR → `unavailable`，有 OCR 但这条路不转写 → `not_wired`。
    """
    state = str(used or "").strip()
    if state:
        return state
    return fallback_fact()[0]


def fallback_fact(*, used: str = "") -> tuple[str, str]:
    """→ ``(状态, 探针给的人话原因)``：**一次**探针，状态与原因同源（不许各探一次）。"""
    state = str(used or "").strip()
    if state:
        return state, ""
    available, reason = ocr_availability()
    return (DEGRADE_NOT_WIRED if available else DEGRADE_UNAVAILABLE), reason


def degradation_sentence(state, count: int, *, engine_note: str = "") -> str:
    """一个降级状态 → **唯一**一句人话（空串 = 这个状态不需要解释）。

    纪律：`ocr_text` 那一支必须带上 :data:`LABEL_OCR_TEXT`；另外两支**不许**暗示
    模型看到过任何图像内容。
    """
    state = str(state or "")
    total = max(0, int(count or 0))
    note = str(engine_note or "").strip()
    if state == DEGRADE_OCR_TEXT:
        engine = f"识别引擎：{note}；" if note else ""
        return (f"这 {total} 张图片没有作为图片送出，模型拿到的是从图里识别出来的文字"
                f"（{LABEL_OCR_TEXT}）：图里的字它可能读得出来，图长什么样它没有看到。"
                + engine).rstrip("；")
    if state == DEGRADE_EMPTY_TEXT:
        engine = f"识别引擎：{note}；" if note else ""
        return (f"这 {total} 张图片没有作为图片送出；本机识别跑过了，但没有从图里读到文字"
                f"：{engine}模型只有工作区里的文件路径。要让它知道图里写了什么，"
                "请把内容贴进正文，或者换一个能看图的模型。")
    if state == DEGRADE_UNAVAILABLE:
        reason = f"（{note}）" if note else ""
        return (f"这 {total} 张图片没有作为图片送出，而且**本机没有可用的本地 OCR**"
                f"{reason}：模型既没有收到图，也没有收到任何从图里转出来的文字，"
                "只有工作区里的文件路径。要让它知道图里写了什么，请把关键内容贴进正文，"
                "或者换一个能看图的模型。")
    if state == DEGRADE_NOT_WIRED:
        return (f"这 {total} 张图片没有作为图片送出，本机虽然有本地 OCR，但这条路径"
                "**不会**自动把图片转成文字：模型拿到的只有文件路径。需要它读图里的"
                "内容时，请把内容贴进正文。")
    return ""


def render_ocr_block(entries, *, engine_note: str = "") -> str:
    """每张图的识别结果 → 放进本轮正文的那一段（模型侧措辞的唯一出处）。

    `entries` 是 ``[(文件名或工作区路径, 识别出的文字, 这张图上没文字/没识别的原因)]``，
    顺序与用户附上的顺序一致。返回值**必须**以 :data:`LABEL_OCR_TEXT` 开头：这一段
    进的是模型正文而不是图片，少这一句就会让模型（和读日志的人）误以为它看过图。
    """
    rows = list(entries or ())
    if not rows:
        return ""
    lines = [
        f"{LABEL_OCR_TEXT} 下面这段文字是从这一轮附带的图片里识别出来的，不是图片本身；"
        "图里的版式、图表和照片内容没有送到模型。",
    ]
    note = str(engine_note or "").strip()
    if note:
        lines.append(f"识别引擎：{note}。")
    for label, text, reason in rows:
        name = str(label or "").strip() or "（未命名图片）"
        body = str(text or "").strip()
        if body:
            lines.append(f"- {name}：")
            lines.extend("  " + line for line in body.splitlines())
        else:
            extra = str(reason or "").strip() or "这张图里没有识别到文字"
            lines.append(f"- {name}：（{extra}）")
    return "\n".join(lines)


def degradation_note(state, count: int, *, engine_note: str = "") -> str:
    """状态 → 一句人话；状态是原生视觉/空时是空串（调用方据此决定要不要说话）。"""
    if not is_degraded(state):
        return ""
    return degradation_sentence(state, count, engine_note=engine_note)


# ---------------------------------------------------------------------- 生产者
#
# 上面的闭集只回答"模型拿到了什么"。真正把 `ocr_text` 产出来的是这两条路：
#
# 1. **默认助手（面板）**：`pet/assistant/image_ocr.py` 在准备附件的那条 worker 线程上跑
#    一次本机 RapidOCR（随包模型，离线），再交给 :func:`produce_ocr_text` 出事实与出处
#    ——这是今天**唯一**的生产调用点；
# 2. **云端可选档**（`pet/assistant/ocr_cloud.py`）：实现完整但**没有生产接线**，
#    `pet/` 里零调用点，设置里也没有开关。它不是任何一条路径的来源。
#
# 三条纪律：
#
# 1. **不转写时逐字节不变**：`ocr is None` 或没有图片时，本函数返回的就是
#    :func:`fallback_fact` 的两个值，不新增任何状态。
# 2. **出处写全**：`ocr_text` 必须带上 basis / provider / page_count / 源 SHA；那不是
#    「多加一个字段」，是把「这段文字是谁认的」变成可核对的事实。
# 3. **失败诚实**：识别失败落回 `unavailable` 并带上原因，**不许**落成 `ocr_text`
#    （否则模型会以为它读到了图里的字）。


def produce_ocr_text(images, *, ocr=None) -> tuple[str, str, dict | None]:
    """这一轮图片降级的**真实**状态，以及（真的认出字时的）出处。

    ``images``：``[(文件名, 字节), …]``；``ocr``：``(文件名, 字节) -> OcrText`` 的可调用对象
    （本机识别见 `pet.assistant.image_ocr`；云端 `pet.assistant.ocr_cloud.recognize`
    今天没有生产接线）。返回 ``(状态, 给用户的一句话/原因, 出处 dict 或 None)``。

    ``ocr is None`` 或没有图片 = 这一轮没有跑识别 = 与没有生产者时完全一致。
    """
    items = []
    for item in images or ():
        try:
            name, data = item
        except (TypeError, ValueError):
            continue
        items.append((str(name or ""), bytes(data or b"")))
    if ocr is None or not items:
        state, reason = fallback_fact()
        return state, reason, None

    results = []
    for name, data in items:
        try:
            results.append(ocr(name, data))
        except Exception as error:  # noqa: BLE001 - 任何失败都只能落成「没有文字」
            code = str(getattr(error, "code", "") or type(error).__name__)
            message = str(error) or code
            return DEGRADE_UNAVAILABLE, f"图片识别失败（{code}）：{message}", None

    providers = []
    pages = 0
    digests = []
    request_ids = []
    purposes = []
    notes = []
    for result in results:
        providers.append(str(getattr(result, "provider", "") or ""))
        pages += int(getattr(result, "page_count", 0) or 0)
        digest = str(getattr(result, "source_sha256", "") or "")
        if digest:
            digests.append(digest)
        request_id = str(getattr(result, "request_id", "") or "")
        if request_id:
            request_ids.append(request_id)
        purposes.append(str(getattr(result, "purpose", "") or ""))
        note = str(getattr(result, "note", "") or "")
        if note:
            notes.append(note)
    provenance = {
        "basis": DEGRADE_OCR_TEXT,
        "provider": providers[0] if providers else "",
        "pageCount": pages,
        "sourceSha256": digests[0] if len(digests) == 1 else "",
        "sources": digests,
        "requestIds": request_ids,
        "purpose": purposes[0] if purposes else "",
    }
    engine_note = " · ".join(
        part
        for part in (
            providers[0] if providers else "",
            f"{pages} 页" if pages else "",
            purposes[0] if purposes else "",
        )
        if part
    )
    if notes:
        engine_note = "；".join([engine_note, *notes]) if engine_note else "；".join(notes)
    return DEGRADE_OCR_TEXT, engine_note, provenance


__all__ = [
    "DEGRADED_STATES",
    "DEGRADE_EMPTY_TEXT",
    "DEGRADE_NATIVE",
    "DEGRADE_NOT_WIRED",
    "DEGRADE_OCR_TEXT",
    "DEGRADE_UNAVAILABLE",
    "LABEL_OCR_TEXT",
    "degradation_note",
    "degradation_sentence",
    "fallback_fact",
    "fallback_state",
    "is_degraded",
    "is_native",
    "ocr_availability",
    "produce_ocr_text",
    "render_ocr_block",
]
