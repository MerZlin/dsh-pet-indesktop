# -*- coding: utf-8 -*-
"""受控执行 v2：`exec_shell` 工具（SPEC §1.12 / §2.5.1 / §3 架构末段）。

模型只能提交 `recipe_id + typed params`，**没有自由命令**（§1.2）。工具层只做三件事：

1. 把 `{recipe_id, params}` 原样交给协调器（闸门、确认、原子段、收尾全在协调器里）；
2. 把结构化结果翻成**模型可见的一段文本**（§1.12：拒绝/失败/取消/超时同样进结果集，
   `body` 先按每流 8 KiB 截断，再交给注册表统一套不可信标记）；
3. 给界面喂执行卡片快照（`progress` 回调，由装配层注入；没有界面时是 None）。

**审计归属**（§2.5.1）：本工具 `audit_mode="none"`——通用 JSONL 一行都不写，执行事件
只由 `pet/agent_exec/audit.py` 按专用 schema 落盘。因此这里**不碰** `AgentAuditLog`。

**唯一允许抛的异常是 `ToolError`**（参数形状不合契约，例如 `params` 给成数组）：
注册表把它翻成一条失败结果 + 原因码，模型能自我纠正，协调器根本没被调用。协调器
本身的拒绝/失败/取消/超时全按状态回来——那些**不许**变成异常，否则会落到注册表的
「外层异常分支」这条潜在旁路。
"""

from __future__ import annotations

from typing import Callable

from .agent_tools import ToolError, ToolOutcome, ToolSpec

__all__ = ["EXEC_TOOL_NAME", "CardSnapshot", "exec_tool", "format_exec_result"]

EXEC_TOOL_NAME = "exec_shell"

#: 回给模型的每流正文字节上限（§2.7.2：先截到 8 KiB 再包裹不可信标记）。
MODEL_BODY_LIMIT_BYTES = 8 * 1024


class CardSnapshot:
    """执行卡片的不可变快照（GUI 侧字段口径见 §2.7.3；这里不 import Qt）。"""

    __slots__ = (
        "request_id", "recipe_id", "status", "code", "exit_code", "out_bytes",
        "err_bytes", "truncated", "duration_ms", "body", "session_id", "turn_uid",
    )

    def __init__(
        self,
        *,
        request_id: str,
        recipe_id: str,
        status: str,
        code: str = "",
        exit_code: int | None = None,
        out_bytes: int = 0,
        err_bytes: int = 0,
        truncated: bool = False,
        duration_ms: int = 0,
        body: str = "",
        session_id: str = "",
        turn_uid: str = "",
    ) -> None:
        self.request_id = str(request_id)
        self.recipe_id = str(recipe_id)
        self.status = str(status)
        self.code = str(code or "")
        self.exit_code = exit_code
        self.out_bytes = int(out_bytes or 0)
        self.err_bytes = int(err_bytes or 0)
        self.truncated = bool(truncated)
        self.duration_ms = int(duration_ms or 0)
        self.body = str(body or "")
        # 归属：多窗口共用一条卡片总线，界面按会话过滤（不是按窗口猜）。
        self.session_id = str(session_id or "")
        self.turn_uid = str(turn_uid or "")

    def as_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "recipe_id": self.recipe_id,
            "status": self.status,
            "code": self.code,
            "exit_code": self.exit_code,
            "out_bytes": self.out_bytes,
            "err_bytes": self.err_bytes,
            "truncated": self.truncated,
            "duration_ms": self.duration_ms,
            "body": self.body,
            "session_id": self.session_id,
            "turn_uid": self.turn_uid,
        }

    def __repr__(self) -> str:  # pragma: no cover - 便于测试失败信息
        return f"CardSnapshot(request_id={self.request_id!r}, status={self.status!r}, code={self.code!r})"


def _decode(chunk: bytes) -> str:
    """§2.7.2：一律按 bytes 采集，`utf-8/errors=replace`（不猜 GBK）。"""
    return (chunk or b"").decode("utf-8", "replace")


def _clip_stream(chunk: bytes, limit: int = MODEL_BODY_LIMIT_BYTES) -> tuple[str, bool]:
    data = chunk or b""
    if len(data) <= limit:
        return _decode(data), False
    return _decode(data[:limit]), True


def format_exec_result(result) -> tuple[str, bool]:
    """把 `ExecResult` 翻成模型可见文本；返回 `(文本, 是否截断)`。"""
    header = [
        f"执行结果：{result.status}/{result.code}",
        f"request_id={result.request_id or '<未建请求>'}",
        f"reason={result.reason}",
    ]
    if result.exit_code is not None:
        header.append(f"退出码={result.exit_code}")
    header.append(f"用时={int(result.duration_ms)}ms")
    header.append(
        f"stdout={int(result.out_bytes)} 字节 / stderr={int(result.err_bytes)} 字节"
        + ("（已达上限被截断）" if result.truncated else "")
    )
    if not result.audit_written:
        header.append("记录失败：审计行没有写成功，这次结果只在此处可见")
    if not result.ok:
        header.append("说明：这次执行没有成功，上面是原因码；用户能看到同一结论。")

    out_text, out_cut = _clip_stream(result.stdout)
    err_text, err_cut = _clip_stream(result.stderr)
    body_parts = []
    if out_text.strip():
        body_parts.append("--- stdout ---\n" + out_text.rstrip())
    if err_text.strip():
        body_parts.append("--- stderr ---\n" + err_text.rstrip())
    if not body_parts:
        body_parts.append("（没有输出）")
    return "\n".join(header) + "\n" + "\n".join(body_parts), bool(out_cut or err_cut)


def _body_for_card(result) -> str:
    """卡片展开视图的**原始**正文（脱敏与 4 KiB 上限在 GUI 侧做，§2.7.3）。"""
    parts = []
    for name, chunk in (("stdout", result.stdout), ("stderr", result.stderr)):
        text = _decode(chunk)
        if text.strip():
            parts.append(f"[{name}]\n{text}")
    return "\n".join(parts)


def _exec_detail(result) -> str:
    """播报用的一句事实补充（v4）：状态码 + 退出码，**不含**命令原文与输出正文。

    失败时返回空串：失败信息由播报的失败行按原因码给，别用一句「跑完了」盖过去。
    """
    if not getattr(result, "ok", False):
        return ""
    parts = [str(getattr(result, "status", "") or "")]
    exit_code = getattr(result, "exit_code", None)
    if exit_code is not None:
        parts.append(f"退出码 {exit_code}")
    return "／".join(part for part in parts if part)


def exec_tool(
    coordinator,
    *,
    turn_uid: str = "",
    session_id: str = "",
    character: str = "",
    progress: Callable[[CardSnapshot], None] | None = None,
    auto_approve: bool = False,
) -> ToolSpec:
    """构造 `exec_shell`（协调器存在时才会被装配层调用，§1.15）。

    `auto_approve`（2026-10-25 授权档位）只改**模型可见的两处文案**与状态行首行：
    装配层每回合按 `trust_active(config)` 现算传进来。它是"如实告知"，不是授权通道——
    真正放不放行由确认面（`pet.chat.exec_trust`）决定，工具层碰不到那件事。
    """
    from ..agent_exec.coordinator import Submission

    def handler(args: dict) -> ToolOutcome:
        payload = args if isinstance(args, dict) else {}
        params = payload.get("params")
        # 非 dict 的 `params`（模型按位置给的数组、或一个字符串）**必须拒**：
        # 折成 `{}` 等于"用户以为它给了参数，实际按缺省值跑"，而且卡上还会显示
        # 一次正常执行。口径与 `fs_write` 的严格参数一致（`ToolError` + 原因码），
        # 而不是静默降级。`null`/缺省仍然是"没有参数"（`py_version` 这类配方靠它）。
        if params is not None and not isinstance(params, dict):
            raise ToolError(
                "params 必须是具名参数对象（例如 {\"script\": \"hello.py\"}）："
                f"现在给的是 {type(params).__name__}，按位置给的数组会被这里丢掉，"
                "所以这次没有提交，也没有弹确认框。",
                code="tool_args_type",
            )
        submission = Submission(
            turn_uid=str(turn_uid or ""),
            session_id=str(session_id or ""),
            character=str(character or ""),
            payload={"recipe_id": payload.get("recipe_id"), "params": params or {}},
        )
        recipe_id = str(payload.get("recipe_id") or "")
        if progress is not None:
            # 「已提交」这一格不是终态：确认与执行都在协调器里，可能被拒绝/超时/取消。
            try:
                progress(CardSnapshot(
                    request_id="", recipe_id=recipe_id, status="pending_confirm",
                    session_id=str(session_id or ""), turn_uid=str(turn_uid or ""),
                ))
            except Exception:  # noqa: BLE001 - 界面快照失败不许影响执行
                pass

        result = coordinator.submit(submission)  # 协调器按状态全包异常，不向工具层抛
        text, cut = format_exec_result(result)
        if progress is not None:
            try:
                progress(CardSnapshot(
                    request_id=str(result.request_id or ""),
                    recipe_id=recipe_id,
                    status=result.status,
                    code=result.code,
                    exit_code=result.exit_code,
                    out_bytes=result.out_bytes,
                    err_bytes=result.err_bytes,
                    truncated=bool(result.truncated),
                    duration_ms=result.duration_ms,
                    body=_body_for_card(result),
                    session_id=str(session_id or ""),
                    turn_uid=str(turn_uid or ""),
                ))
            except Exception:  # noqa: BLE001
                pass
        status_lines = (
            (
                f"🖥️ 免确认执行：{recipe_id or '<未知配方>'}"
                if auto_approve
                else f"🖥️ 准备执行：{recipe_id or '<未知配方>'}"
            ),
            f"　{result.status}/{result.code}" + ("（已截断）" if result.truncated else ""),
        )
        return ToolOutcome(text, bool(result.ok), status_lines, code=str(result.code),
                           detail=_exec_detail(result))

    # 两版描述（`always` 档必须明说不会弹确认框，否则模型会告诉用户"会弹框问你"，
    # 而实际上没问——那是模型在撒谎，不是风格问题）。
    confirm_note = (
        "\n每次执行都会弹一次确认框；用户拒绝后本回合不再接受执行请求。"
        "只能执行上面列出的配方，别的命令不存在。"
    )
    auto_note = (
        "\n用户已开启**免确认执行**：提交后会直接运行，**不会弹确认框**，也不会再问一次。"
        "用户拒绝后本回合不再接受执行请求；预算、单槽、指纹账本与审计记录照旧。"
        "只能执行上面列出的配方，别的命令不存在。"
    )
    return ToolSpec(
        name=EXEC_TOOL_NAME,
        description=(
            "在受控执行器里运行一条**内置配方**（不能自由拼命令）。可用配方与参数：\n"
            + _recipe_catalog_text()
            + (auto_note if auto_approve else confirm_note)
        ),
        parameters={
            "type": "object",
            "properties": {
                "recipe_id": {"type": "string", "description": "配方 id（必须是下面列出的之一）"},
                "params": {
                    "type": "object",
                    "description": "配方的具名参数（int 直接给数字，relpath 给工作区相对路径）",
                    "additionalProperties": True,
                },
            },
            "required": ["recipe_id"],
        },
        handler=handler,
        audit_mode="none",
        # 执行类动作：会起子进程、能改工作区里的文件。它自己的确认面在协调器里
        # （每次提交都过确认卡，或用户已落盘的免确认授权），注册表这一层不再重复问。
        read_only=False, destructive=True,
    )


def _recipe_catalog_text() -> str:
    """模型可见的配方清单（从配方表演化，不手抄一份）。

    分模块配方（`py_module`）逐模块写一行：模型必须知道「哪个模块收哪些参数」，
    否则它会理所当然地把 `select` 传给 `ruff`——那是未知参数，会被硬拒。
    """
    from ..agent_exec.recipes import RECIPES

    def _spec_text(spec) -> str:
        text = f"{spec.name}:{spec.kind}"
        if spec.kind == "int":
            text += f"（{spec.minimum}..{spec.maximum}）"
        elif spec.kind == "enum":
            text += f"（{'/'.join(spec.choices)}）"
        elif spec.kind == "short_text":
            text += f"（{spec.max_chars} 字符内）"
        if not spec.required:
            text += "，可选"
        return text

    lines = []
    for recipe in RECIPES:
        if recipe.variants:
            selector = recipe.spec(recipe.module_param)
            lines.append(
                f"- {recipe.recipe_id}（{recipe.min_tier.label}）："
                f"{_spec_text(selector)}；模块与各自的参数（别的参数一律拒收）："
            )
            for variant in recipe.variants:
                own = "、".join(_spec_text(spec) for spec in variant.params) or "无参数"
                lines.append(f"    · module={variant.module}：{own}")
            continue
        params = ", ".join(_spec_text(spec) for spec in recipe.params) or "无参数"
        lines.append(f"- {recipe.recipe_id}（{recipe.min_tier.label}）：{params}")
    return "\n".join(lines)
