# -*- coding: utf-8 -*-
"""人工核对（`goal.attestManual`）的判定与措辞（**零 Qt**）。

## 这一块补的是什么

判据种类 `manual`（"用户自己核对"）在引擎里早就落地了：`crates/pet-harness/src/goals/`
的 `CriterionKind::Manual`、`GoalPort::attest_manual` 与它的 RPC 用例，参数表在
`crates/pet-types/src/contracts/ipc.rs` 的 `goalAttestManualParams`。助手对话的目标条
把用户的签认交给 `GoalPage.attest()`，由它使用本模块判定并委托引擎记录。

本模块只做两件事，都不碰 Qt：把一张目标卡算成"这条判据现在能不能核对、缺什么"
（[`manual_targets`] / [`AttestTarget`]），以及把这件事的措辞固定下来。

## 三条不许让

1. **措辞绝不说「已验证 / 已完成」。** 服务端记的是 `user_attested`
   （`goals/service.rs` 的 `attest_manual_record`：`"status":"user_attested"`、
   `"reason":"accepted by the user; not independently verified"`），它的意思是
   "我看过并承担确认"，机器验证才配说验证。签名本身会**让目标完成**——`covered` 之后
   `attest_manual_record` 写 `GoalStatus::Completed`，因为每个 required 判据都有了
   自己那一档的通过证明（2026-12-08 校正：此处原先写"manual 永远不会让目标变成
   completed"，那句话在引擎支持初始基准签认之后已经不成立）。完成与否照引擎的
   `status` 说，但每一句都要说清"这是你的话，不是机器验证"，本层产出的文字一律避开
   [`FORBIDDEN_CLAIMS`] 里的词。
2. **参数缺一律不许猜。** `attempt` / `workspaceDigest` / 五维身份 + `turnId` 缺席时
   不许编默认值，只许把"缺什么"说出来（[`MISSING_REASONS`]）。也**不许借别的字段
   顶替**：`evidence[].attempt` 是上一轮**观测**发生在第几次，不是这次核对归属的尝试
   序号，拿它充当 `attempt` 就是给核对安一个假日期。
3. **`revision_conflict` 如实说，不静默重试。** 引擎按 `expectedRevision` 比对
   （`goals/rpc.rs` 的 `if version != expected { refused("revision_conflict") }`）：
   冲突说明"用户看的这张卡已经过期"，正确反应是把**最新状态**读回来给他看，而不是拿
   新 revision 悄悄再发一次——那等于替用户按了一下他没看过的卡。

## 参数的出处（唯一真源在引擎，不在这一层）

| 参数 | 从哪读 | 读不到时 |
| --- | --- | --- |
| `criterionId` | `acceptance.criteria[].id`（本来就是卡片的一部分） | — |
| `attempt` | 判据对象自带的 `attempt` | 标 `attempt` 缺失 |
| `turnId` | **判据行自带的 `turnId`**（引擎把回合和那次核对归属的 `attempt` 写在同一行） | 标 `turnId` 缺失——**不许**拿注入身份里别的回合顶替 |
| `workspaceDigest` | 判据自带的 `workspaceDigest`，否则卡片顶层的 `workspaceDigest` | 标 `workspaceDigest` 缺失（**非法摘要也算缺**，见 [`is_digest`]） |
| `identity`（五维 + `instanceEpoch`） | 注入点给的映射/取值函数；产品里那一个是 [`connection_identity`]（连接上 `hello` 报的三维 + 产品唯一的后端 + 当前会话） | 标 `identity`，并**点名缺哪一维**（[`identity_gaps`]） |

## 回合为什么要单独从判据行取

`goals/rpc.rs::uncovered_facts` 把 `attempt` 与 `turnId` 成对折进同一行。已有判据证据时，
使用那次判定的序号和回合；模型创建的目标尚无推进时，使用创建依据的回合和当前工作区摘要，
不冒称那次回合已校验过产物。所以这一层也只认
成对的那一份——判据行给了就是它，行上没给就是"这次尝试的回合不可知"，此时注入身份自带的
回合**不是**替身：它多半是"现在这一轮"的回合，而人要核对的是一次**已经过去**的尝试，
把它补上去，记下的就是一次说不清是谁判的核对。`attempt` 与 `turnId` 的关系同理，两者
都只从那一行来（见 [`MISSING_REASONS`] 与 `tests/test_assistant_goal_page.py` 里
「回合取判据行给的那一个」那几条）。

所以"现在还不能核对"这句话现在只在**真的缺东西**时说：引擎把四个事实折进判据行、宿主
给出五维身份之后，这一页不需要再改就能按。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..harness_client.identity import is_namespaced_id

#: 按钮上的字。它说的是"我核对了"，不是"它通过了"。
ATTEST_BUTTON_TEXT = "我已核对"

#: 说明输入框的提示语（照 `reconcile_card` 的口径：没有说明的确认等于没有核对）。
NOTE_PLACEHOLDER = "你核对到了什么（例如：报告第 3 节的数字与源表一致）"

#: 契约上界：`confirmationText` 是 `string().min_len(1).max_len(16000)`，按**字节**算。
CONFIRMATION_MAX_BYTES = 16_000

#: `pet_kernel::canonical::DIGEST_PREFIX` / `is_digest`：`sha256:` + 64 个小写十六进制。
DIGEST_PREFIX = "sha256:"

#: 服务端对人工核对记下的那一档（`goals/service.rs`）。
SERVER_RECORD = "user_attested"
CONFIRMED_CAPTION = "你已核对（非机器验证）"

#: 人工核对**永远**不该用的说法。机器验证才配用它们。
FORBIDDEN_CLAIMS = ("已验证", "已完成", "验证通过", "已核验")

#: 卡片上那一段的固定口径：说清记的是什么、不是什么。
#: 2026-12-08：引擎会把「全部 required 判据都满足（其中 manual 那一档由你本人签认）」
#: 记成完成，所以这里不再说"不会让目标变成完成状态"——那句话现在是假的。完成与否由
#: 引擎的判据表判定；产品只说"这是你的话，不是机器验证"。
MEANING_CAPTION = (
    "「我已核对」记下的是你的话：我看过，并承担确认。"
    f"服务端记的是 {SERVER_RECORD}；这不算机器验证——它只把这一条判据按你的话记下来，"
    "完成与否由引擎的判据表判定。"
)

#: 缺参数时的一句人话。键就是 [`AttestTarget.missing`] 里的代号。
MISSING_REASONS = {
    "machine_pending": "仍有机器判据未通过，不需要你签认",
    "proposal_pending": "助手还没有交付可供签认的结果",
    "terminal": "缺 terminal —— 这条目标已经结束（completed / cancelled），引擎不再接受新的核对",
    "identity": "缺 identity —— 界面拿不到这次会话的五维身份"
                "（profileId / instanceId / backendId / sessionId / branchId）",
    "turnId": "缺 turnId —— 判据行没有写这次尝试属于哪个回合。人工核对必须归属到一个"
              "具体回合，而页面不会替它从别处挑一个（注入身份里的回合是「现在这一轮」，"
              "不是判过这条判据的那一次）",
    "attempt": "缺 attempt —— 引擎没有把这条判据这次要核对的尝试序号交给界面",
    "workspaceDigest": "缺 workspaceDigest —— 引擎没有把这次核对对应的 workspace 摘要交给界面"
                       "（不是合法 `sha256:` 摘要的也算缺）",
}

#: 身份的五个必需维度（`pet_kernel::Identity::validate`）。
IDENTITY_FIELDS = ("profileId", "instanceId", "backendId", "sessionId", "branchId")


class AttestRefusal(RuntimeError):
    """本地就该挡住的一次核对（参数不全 / 说明不合格）。`missing` 是缺的代号。"""

    def __init__(self, message: str, *, missing: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.missing = tuple(missing)


@dataclass(frozen=True)
class AttestTarget:
    """一条可核对的人工判据：引擎给的事实 + 现在缺什么。"""

    criterion_id: str
    statement: str
    revision: int
    uncovered: bool
    attested: bool
    attempt: int | None = None
    #: 判据行自带的回合（这次尝试属于哪一次）。空串 = 行上没给，别处也不许补。
    turn_id: str = ""
    workspace_digest: str = ""
    missing: tuple[str, ...] = ()
    #: `identity` 缺的具体维度（`missing` 只说"缺 identity"，这一项点名是哪一维）。
    gaps: tuple[str, ...] = ()
    evidence_ref: str = ""

    @property
    def can_attest(self) -> bool:
        return not self.missing

    def attribution_text(self) -> str:
        """「你核对的是哪一次尝试」：把 attempt 与它的回合摊开。

        归属回合由引擎确定；核对的内容仍由用户填写，不能拿回合冒称机器判据。
        """
        if not self.attempt or not self.turn_id:
            return ""
        return (
            f"你核对的是第 {self.attempt} 次尝试（回合 {self.turn_id}）——"
            "核对绑定到列出的摘要，不是现在这个状态的自动判定。"
        )

    def params_text(self) -> str:
        """把这条判据的四个参数摊给用户看（缺的照实写缺）。"""
        parts = [
            f"判据 {self.criterion_id}",
            f"attempt {self.attempt}" if self.attempt else "attempt 缺",
            f"turnId {self.turn_id}" if self.turn_id else "turnId 缺",
            f"workspaceDigest {self.workspace_digest}" if self.workspace_digest
            else "workspaceDigest 缺",
            f"预期 revision {self.revision}",
        ]
        lines = [" · ".join(parts)]
        attribution = self.attribution_text()
        if attribution:
            lines.append(attribution)
        if not self.can_attest:
            lines.append(self.missing_text())
        return "\n".join(lines)

    def missing_text(self) -> str:
        if not self.missing:
            return "这条判据现在可以核对：写完说明再点「我已核对」。"
        return "现在还不能核对：" + "；".join(
            self._reason_for(code) for code in self.missing
        ) + "。"

    def attested_text(self) -> str:
        """已经核对过的这一条：谁记的、记的是什么。"""
        if not self.attested:
            return ""
        return (
            f"你已经核对过这条判据：服务端记的是 {SERVER_RECORD}"
            "（你的话，不是机器验证）。"
        )

    def _reason_for(self, code: str) -> str:
        """缺项的人话。`identity` 单独处理：缺五维里的哪一维必须点名。"""
        if code == "identity" and self.gaps:
            return (
                "缺 identity 里的 " + "、".join(self.gaps)
                + " —— 这几维没给全，引擎会判「身份对不上这台宿主」"
            )
        return MISSING_REASONS.get(code, code)


def is_digest(value: Any) -> bool:
    """与 `pet_kernel::canonical::is_digest` 同一条规则（`sha256:` + 64 位小写十六进制）。"""
    if not isinstance(value, str) or not value.startswith(DIGEST_PREFIX):
        return False
    rest = value[len(DIGEST_PREFIX):]
    return len(rest) == 64 and all(
        character in "0123456789abcdef" for character in rest
    )


def identity_gaps(identity: Any) -> tuple[str, ...]:
    """身份具体缺哪几维（空元组 = 够用）。**不含 `turnId`**：回合归判据行管。

    `instanceEpoch` 与五维一起判：引擎（`pet_kernel::Identity::validate`）要的是六个数，
    只是它把前五个叫"维度"。少一个就发不出去，所以这里一并点名。
    """
    if not isinstance(identity, Mapping):
        return (*IDENTITY_FIELDS, "instanceEpoch")
    gaps = [name for name in IDENTITY_FIELDS if not is_namespaced_id(identity.get(name))]
    epoch = identity.get("instanceEpoch")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        gaps.append("instanceEpoch")
    return tuple(gaps)


def identity_missing(identity: Any) -> tuple[str, ...]:
    """身份缺到什么程度（`AttestTarget.missing` 的代号）。空元组 = 够用。

    只判五维 + `instanceEpoch`。`turnId` **不在这里**：它由判据行提供（见
    [`manual_targets`]），注入的那份身份自带回合也不算数——引擎
    （`goals/service.rs` 的 `validate_attestation_identity`）见到 `turn_id.is_none()`
    会直接拒绝，而补进去的那个回合必须是判过这条判据的那一次。缺哪一维见
    [`identity_gaps`]（同一份判定的另一种问法：代号 vs 维度名）。
    """
    return ("identity",) if identity_gaps(identity) else ()


def connection_identity(connection: Any, *, session_id: Any = None) -> dict:
    """这条连接与这个会话**读得到**的身份：五维 + `instanceEpoch`，读不到的不出现。

    | 维度 | 出处（唯一真源） |
    | --- | --- |
    | `profileId` / `instanceId` / `instanceEpoch` | 连接上 `hello` 报的那份（`client.hello`，握手时服务端说的） |
    | `backendId` | 产品唯一的线上后端（`harness_client.client.BACKEND_DEFAULT`） |
    | `sessionId` | 当前会话的线上写法（`harness_session.session_token`） |
    | `branchId` | 产品唯一挂上去的那条分支（`harness_session.BRANCH_DEFAULT`） |

    读不到的那一维**不出现在返回值里**，交给 [`identity_gaps`] 点名——页面于是说
    「现在还不能核对：缺 identity 里的 sessionId」。填一个默认值就是替引擎编一份它没说过
    的事实，而那正是 `goals/service.rs` 的 `validate_attestation_identity` 要挡的东西。

    为什么 `sessionId`/`branchId` 取**当前连接**而不是"被判那一回合"：服务端只比
    profile / instanceEpoch / instanceId（对 lease holder）并要求 `turnId` 在场
    （`goals/service.rs:53-65`），再加一条 backend 比对（`goals/rpc.rs` 的
    `attest_manual`）；`sessionId`/`branchId` 只被 `Identity::validate` 要求是
    namespaced id，**从不与被判回合的会话相比**——目标记录里也没有那两个字段
    （`goals/fold.rs` 的 `GoalRecord`）。被判的回合由判据行给（[`manual_targets`]），
    两者在 [`attest_params`] 里各就各位。
    """
    found: dict[str, Any] = {}
    hello = _hello_of(connection)
    if hello is not None:
        for name, value in (
            ("profileId", getattr(hello, "profile_id", "")),
            ("instanceId", getattr(hello, "instance_id", "")),
        ):
            text = str(value or "").strip()
            if text:
                found[name] = text
        epoch = getattr(hello, "instance_epoch", 0)
        if not isinstance(epoch, bool) and isinstance(epoch, int) and epoch >= 1:
            found["instanceEpoch"] = epoch
    backend = _backend_default()
    if backend:
        found["backendId"] = backend
    token = _session_of(session_id)
    if token:
        found["sessionId"] = token
    branch = _branch_default()
    if branch:
        found["branchId"] = branch
    return found


def _hello_of(connection: Any):
    """这条连接的 `hello`（拿不到 = `None`）。**不**在这里发起握手：没连上就是没有那一半。"""
    client = getattr(connection, "client", None)
    if not callable(client):
        return None
    try:
        return getattr(client(), "hello", None)
    except Exception:  # noqa: BLE001 - 连不上/握手未完成都归成"这一维读不到"
        return None


def _backend_default() -> str:
    from ..harness_client.client import BACKEND_DEFAULT

    return str(BACKEND_DEFAULT)


def _branch_default() -> str:
    from .harness_session import BRANCH_DEFAULT

    return str(BRANCH_DEFAULT)


def _session_of(product_session_id: Any) -> str:
    """产品会话 id → 线上 `sessionId`。空的一律返回空串。

    `session_token("")` 会散列出一个**看着合法**的会话（`session:<sha256 前 24 位>`），
    那是一个编出来的会话，不是这个人的当前会话——所以空值在这里就断掉，不进映射函数。
    """
    raw = str(product_session_id or "").strip()
    if not raw:
        return ""
    from .harness_session import session_token

    return str(session_token(raw))


def confirmation_error(note: Any) -> str:
    """说明折不折得动契约。空串 = 合格。"""
    text = str(note or "").strip()
    if not text:
        return "请先写下你核对到了什么：没有说明的确认等于没有核对。"
    size = len(text.encode("utf-8"))
    if size > CONFIRMATION_MAX_BYTES:
        return (
            f"核对说明最多 {CONFIRMATION_MAX_BYTES} 字节（现在 {size} 字节），"
            "请精简后再提交。"
        )
    return ""


def manual_criteria(card: Any) -> list[dict]:
    """卡片上 `kind == manual` 的那些判据（保持引擎给的次序）。"""
    acceptance = _field(card, "acceptance", {}) or {}
    rows = acceptance.get("criteria") if isinstance(acceptance, Mapping) else None
    return [
        dict(row)
        for row in (rows or [])
        if isinstance(row, Mapping) and str(row.get("kind") or "") == "manual"
    ]


def manual_targets(card: Any, *, identity: Any = None) -> list[AttestTarget]:
    """这张卡片上每一条人工判据的核对条件。没有人工判据 = 空表。"""
    criteria = manual_criteria(card)
    if not criteria:
        return []
    uncovered = {str(item) for item in (_field(card, "uncovered", []) or [])}
    evidence = [
        dict(item)
        for item in (_field(card, "evidence", []) or [])
        if isinstance(item, Mapping)
    ]
    status = str(_field(card, "status", "") or "")
    revision = int(_field(card, "revision", 0) or 0)
    card_digest = _field(card, "workspace_digest", "") or _field(card, "workspaceDigest", "")
    shared = identity_missing(identity)
    gaps = identity_gaps(identity)
    acceptance = _field(card, "acceptance", {}) or {}
    #: 引擎点名「还没过」的那些判据（`acceptance::uncovered`，只含 required）。
    #: 这一层不再拿 evidence 自己推一遍：那会漏掉"证据属于上一修订 / 独立性对不上"，
    #: 于是出一个引擎必然拒掉的签认按钮。
    machines = [row for row in acceptance.get("criteria", ())
                if isinstance(row, Mapping) and row.get("required") is True
                and row.get("kind") != "manual"
                and str(row.get("id") or "") in uncovered]
    proposals = _field(card, "completion_proposals")
    targets = []
    for criterion in criteria:
        criterion_id = str(criterion.get("id") or "")
        attempt = criterion.get("attempt")
        if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
            attempt = None
        # 回合**只**从判据行取：引擎把 `attempt` 与 `turnId` 成对写在同一行，行上没有就
        # 说明这次尝试的回合不可知——注入身份里那个回合不是它的替身。
        turn = str(criterion.get("turnId") or "")
        turn = turn if is_namespaced_id(turn) else ""
        digest = str(criterion.get("workspaceDigest") or card_digest or "")
        digest = digest if is_digest(digest) else ""
        missing: list[str] = []
        if status in {"completed", "cancelled"}:
            missing.append("terminal")
        if machines:
            missing.append("machine_pending")
        # `waiting_review` 本身就是引擎的"工作已提交验收"：提案闸是给 `waiting_user` 用的
        # （模型还没提完成），这一档再拿 `completionProposals` 挡一次，就等于拒绝一个
        # 引擎已经点名等人签认的入口。
        if (status != "waiting_review" and _field(card, "consumed_turns", 0)
                and proposals == 0):
            missing.append("proposal_pending")
        missing.extend(shared)
        if attempt is None:
            missing.append("attempt")
        if not turn:
            missing.append("turnId")
        if not digest:
            missing.append("workspaceDigest")
        attestation = next((item for item in evidence if _is_attested(item, criterion_id)), {})
        targets.append(
            AttestTarget(
                criterion_id=criterion_id,
                statement=str(criterion.get("statement") or ""),
                revision=revision,
                uncovered=criterion_id in uncovered,
                attested=bool(attestation),
                evidence_ref=str(attestation.get("evidenceRef") or ""),
                attempt=attempt,
                turn_id=turn,
                workspace_digest=digest,
                missing=tuple(missing),
                gaps=gaps,
            )
        )
    return targets


def attest_params(
    *,
    goal_id: str,
    target: AttestTarget,
    note: Any,
    identity: Any,
    mutation_id: str,
) -> dict:
    """拼出 `goal.attestManual` 的整份参数；任何一项不合格就抛 [`AttestRefusal`]。

    这里是唯一一处拼参数的地方：宁可抛，也不许给缺项填默认值——填一个默认值等于替
    引擎编一份它没说过的事实。

    身份也是在这里合上的：五维 + `instanceEpoch` 由宿主注入，`turnId` 取**判据行**那一个。
    注入的那份身份自带 `turnId` 时会被行上的覆盖掉——那个值多半是"现在这一轮"的回合，
    与这次要核对的尝试不是同一个。
    """
    if target.missing:
        raise AttestRefusal(target.missing_text(), missing=target.missing)
    if not str(goal_id or "").strip():
        raise AttestRefusal("找不到这条目标，先刷新列表再核对。")
    problem = confirmation_error(note)
    if problem:
        raise AttestRefusal(problem)
    wire_identity = dict(identity)
    wire_identity["turnId"] = target.turn_id
    return {
        "identity": wire_identity,
        "goalId": str(goal_id),
        "expectedRevision": int(target.revision),
        "criterionId": target.criterion_id,
        "workspaceDigest": target.workspace_digest,
        "attempt": int(target.attempt or 0),
        "confirmationText": str(note).strip(),
        "mutationId": str(mutation_id),
    }


def refusal_text(reason: Any) -> str:
    """被引擎拒了：一句话，且**不**替用户重试。"""
    text = str(reason or "").strip()
    return {
        "revision_conflict": "这条目标已经变过，请看最新状态再核对（不会替你重试）。",
        "goal revision conflict or terminal goal":
            "这条目标已经变过或已经结束，请看最新状态再核对（不会替你重试）。",
        "unknown manual criterion": "服务端不认这条判据，列表可能已经过期，刷新后再看。",
        "manual attestation identity does not match this host":
            "这次核对的会话身份对不上这台宿主，换一个回合再核对。",
        "backend mismatch": "这次核对的后端和引擎不一致，请在这台宿主上重新核对。",
    }.get(text, f"引擎没有记下这次核对：{text or '没有给原因'}")


def recorded_text(reply: Any) -> str:
    """记下来了之后该说的话：记的是谁的话、不是什么。

    2026-12-08：引擎会把「全部 required 判据都满足（其中 manual 那一档由你本人签认）」
    记成完成。所以这里不再断言"不会变成完成状态"——那句话在 completed 上是假的；
    完成与否只照引擎的 `status` 说，并且一定带上"不是机器验证"。
    """
    status = str((reply or {}).get("status") or "") if isinstance(reply, Mapping) else ""
    text = f"引擎记下了你的核对（{SERVER_RECORD}）：这是你的话，不算机器验证。"
    if status == "waiting_user":
        return text + "目标仍在等你处理其余判据。"
    if status == "waiting_review":
        return text + "目标仍在等你验收其余判据。"
    if status == "completed":
        return text + "目标按判据表记为完成——依据是你本人的核对，不是机器核验。"
    return text + "目标是否完成，只看引擎的判据表。"


def _is_attested(item: Mapping, criterion_id: str) -> bool:
    return bool(
        str(item.get("criterionId") or "") == criterion_id
        and item.get("passed") is True
        and str(item.get("independence") or "") == SERVER_RECORD
        and is_digest(str(item.get("evidenceRef") or ""))
    )


def _field(source: Any, name: str, default: Any = None) -> Any:
    if isinstance(source, Mapping):
        return source.get(name, default)
    return getattr(source, name, default)
