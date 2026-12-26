# -*- coding: utf-8 -*-
"""「这算不算做完」的另外两档：**按产物校验** 与 **按评分规则**。

## 这一块补的是什么

`goal_page.GoalPage.create` 原来只会写两种判据：一条命令（`check`）和"你自己核对"
（`manual`）。Rust 侧的 `CriterionKind` 有四档（`crates/pet-harness/src/goals/acceptance.rs`），
`artifact` 与 `rubric` 在产品里**连一个入口都没有**——于是"看产物做完没有"和"按评分规则
判完没有"这两种口径，用户既表达不了、也改不了，虽然判定引擎早就在跑
（`goals/service.rs` 的 `evaluate_artifact` / `evaluate_rubric`）。本模块就是那两档的形状，
外加 rubric 那一档绕不开的一件事实：**judge 是宿主注册的进程**。

## 字段从哪来（唯一真源在引擎，不在这一层）

| 判据 | `evidence` 必填键 | 出处 |
| --- | --- | --- |
| `check` | `command` `cwd` `timeoutMs` `maxOutputBytes` `expectedExit` | `acceptance.rs` 的 `validate` |
| `artifact` | `path`、`expect`（非空对象，键只认 `exists`/`sha256`/`sizeMin`） | 同上 + `service.rs::evaluate_artifact` |
| `rubric`（已落盘） | `rubricRef` `judgeRef` `rubricSha`（`sha256:` + 64 位小写十六进制） | 同上 + `service.rs::evaluate_rubric` |
| `rubric`（人写） | `judgeRef` + `rubricText`（服务端落成 blob 后回填上面那三个键） | 同上 + `goals/rubric_text.rs` |
| `manual` | `{}`（空对象，`independence` 必须是 `user_attested`） | 同上 |

`independent` 那一条是硬判据：`(kind == manual) != (independence == user_attested)` 一律
拒收，所以本模块造出来的非人工判据只写 `machine`。

rubric 那一档有两份**同一个东西**的两种形状，是因为写入面只有一条：`ipc/1` 只有
`blob.read`，产品没有任何通用写 blob 的口子。所以"人写一条规则"只能把**文本**交给
`goal.create`（形状见 [`rubric_text_evidence`]），由它落盘并回填地址；[`rubric_evidence`]
收的是别处已经存在的那份 blob 的引用（W61 的形状，今天仍逐字节有效）。

## 三条不许让的规矩

1. **形状照抄，不自造。** 这里只把 Rust 的 `validate` 重写一遍（拒收的理由也照抄），
   不发明第五种写法、不替用户补默认期望——补出来的期望与用户自己声明的那条在提交里
   长得一模一样，那个区别就再也找不回来了。
2. **rubric 没有注册的 judge = 不可用，不是"建了再说"。** 引擎在判的那一步才会发现
   `judgeRef` 没注册，记一条 `judge_unavailable` 的证据（`service.rs::evaluate_rubric`：
   `self.store.root().join("goal-judges.json")`）。那等于让用户先按下一个"看起来建成了"
   的按钮，再在几天后读到一条永远不通过的判据。所以这一档在**建之前**就问宿主：
   [`host_judges`] 读注册表、[`JudgeRegistry.status`] 回答"这一条能不能跑"，不能就具名
   说不可用 + 给出下一步（哪个文件、那条长什么样）。
3. **产物档的措辞只有一份。** 那句话在 `harness_lane.ARTIFACT_SCOPE_TEXT`（W58 落地的那
   一档：核对的是这一轮真的写下的字节，**没有**跑任何功能检查）。本模块不另写一句近义话，
   只在本机读不到那一份时留空（[`artifact_scope_text`]），让调用方少说一句而不是编一句。

本模块零 Qt：判定要能在没有窗口的进程里直接跑真值表。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "ARTIFACT_EXPECT_KEYS",
    "ARTIFACT_MEANING",
    "ARTIFACT_TIER_LABEL",
    "CriteriaError",
    "DIGEST_PREFIX",
    "JUDGE_MAX_OUTPUT_BYTES_MAX",
    "JUDGE_REGISTRY_NAME",
    "JUDGE_TIMEOUT_MS_MAX",
    "JudgeRegistry",
    "JudgeStatus",
    "KIND_ARTIFACT",
    "KIND_CHECK",
    "KIND_MANUAL",
    "KIND_RUBRIC",
    "RUBRIC_TEXT_KEY",
    "RUBRIC_TIER_LABEL",
    "artifact_criterion",
    "artifact_evidence",
    "artifact_scope_text",
    "artifact_statement",
    "find_store_root",
    "host_judges",
    "is_digest",
    "rubric_criterion",
    "rubric_evidence",
    "rubric_refs",
    "rubric_statement",
    "rubric_text_evidence",
]


class CriteriaError(ValueError):
    """这条判据发不出去：形状与 Rust 的 `validate` 不一致（页面当场说原因）。"""


#: `pet_kernel::canonical::DIGEST_PREFIX` / `is_digest` 的同一套形状。
DIGEST_PREFIX = "sha256:"
_HEX = re.compile(r"^[0-9a-f]{64}$")

KIND_CHECK = "check"
KIND_ARTIFACT = "artifact"
KIND_RUBRIC = "rubric"
KIND_MANUAL = "manual"

#: rubric 判据里"人写的规则"那一格（Rust 侧 `goals/rubric_text.rs::RUBRIC_TEXT_FIELD`）。
#: 服务端收到它就把文本落成内容寻址的 blob，并把 `rubricRef` + `rubricSha` 回填。
RUBRIC_TEXT_KEY = "rubricText"

INDEPENDENCE_MACHINE = "machine"
INDEPENDENCE_USER_ATTESTED = "user_attested"

#: 产物期望**只认**这三个键（`service.rs::evaluate_artifact` 对多出来的键直接拒收）。
ARTIFACT_EXPECT_KEYS = ("exists", "sha256", "sizeMin")

#: 宿主注册表的位置与形状（`service.rs` 读 `<store>/goal-judges.json`，
#: 每一条由 `goals/process_judge.rs::ProcessRubricJudge` 反序列化）。
JUDGE_REGISTRY_NAME = "goal-judges.json"
#: 与 Rust `goals/process_judge.rs` 同一条边界（绝对值/1～120000 ms/1～1048576 B）。
#: 若未来放开 judge 超时，两侧必须同改并保留跨语言一致性测试。
JUDGE_TIMEOUT_MS_MAX = 120_000
JUDGE_MAX_OUTPUT_BYTES_MAX = 1_048_576

ARTIFACT_TIER_LABEL = "按产物校验"
RUBRIC_TIER_LABEL = "按评分规则"

#: 产物档说的是什么（与 W58 那一档同一个口径：只核对字节，不做功能检查）。
#: 一句话、一行放得下：这一页的竖向空间有预算（见 `evidence/45` 那一批的实测）。
ARTIFACT_MEANING = "只核对这一轮真的写下的那份文件（在不在、摘要、大小），不跑功能检查。"

#: 「判不了」的那一句必须能被人一眼认出来，所以前缀固定。
UNAVAILABLE_PREFIX = "不可用"

_REGISTRY_NEXT_STEP = (
    "把 {path} 建成一个 JSON 对象："
    '{{"judge:你的名字": {{"command": ["<judge 可执行文件的绝对路径>", "..."], '
    '"timeoutMs": 5000, "maxOutputBytes": 4096}}}}，然后重开这一页。'
)
_ADD_JUDGE_NEXT_STEP = (
    "在 {path} 里加一条 "
    '"{ref}": {{"command": ["<judge 可执行文件的绝对路径>", "..."], '
    '"timeoutMs": 5000, "maxOutputBytes": 4096}}，然后重开这一页。'
)
_FIX_JUDGE_NEXT_STEP = (
    "改 {path} 里的那一条：command 首项要绝对路径、"
    "timeoutMs 在 1～120000 之间、maxOutputBytes 在 1～1048576 之间。"
)


# ---------------------------------------------------------------------------
# 摘要与数字：形状只认引擎认的那几种
# ---------------------------------------------------------------------------


def is_digest(value: Any) -> bool:
    """`sha256:` + 64 位小写十六进制（`pet_kernel::canonical::is_digest`）。"""
    text = str(value or "")
    return text.startswith(DIGEST_PREFIX) and bool(_HEX.match(text[len(DIGEST_PREFIX):]))


def _required_digest(raw: Any, *, what: str) -> str:
    """不写就得拒：判据里少一份摘要，引擎那条判据永远不等式成立。"""
    text = str(raw or "").strip()
    if text.startswith("blob:"):
        text = text[len("blob:"):]
    if not text:
        raise CriteriaError(f"{what}是必填的：没有它，引擎那边这条判据永远对不上。")
    if not text.startswith(DIGEST_PREFIX):
        text = DIGEST_PREFIX + text
    if not is_digest(text):
        raise CriteriaError(
            f"{what}要写成 {DIGEST_PREFIX}<64 位小写十六进制>"
            f"（收到 {str(raw)!r}：不补全就永远比不上引擎记下的那份摘要）。"
        )
    return text


def _optional_digest(raw: Any, *, what: str) -> str:
    text = str(raw or "").strip()
    return _required_digest(text, what=what) if text else ""


def _size_min(raw: Any) -> int:
    if raw is None or raw == "":
        return 0
    if isinstance(raw, bool):
        raise CriteriaError("最小字节要写一个整数。")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError) as error:
        raise CriteriaError("最小字节要写一个整数（留空 = 不要求）。") from error
    if value < 0:
        raise CriteriaError("最小字节不能是负数。")
    return value


# ---------------------------------------------------------------------------
# artifact：路径 + 只认三个键的 expect
# ---------------------------------------------------------------------------


def artifact_evidence(path: Any, *, exists: bool = True, sha256: Any = "",
                      size_min: Any = 0) -> dict:
    """`artifact` 判据的 `evidence`：`{path, expect{exists|sha256|sizeMin}}`。

    `expect` 空对象在 Rust 侧就是 `invalid artifact expectations`，所以这里直接拒——
    "要不要证明存在"这一件事必须由用户勾一下，不能替他默认。
    """
    text = str(path or "").strip()
    if not text:
        raise CriteriaError("产物判据要写一条工作区内的相对路径，否则引擎没有可核对的东西。")
    expect: dict = {}
    if exists:
        expect["exists"] = True
    digest = _optional_digest(sha256, what="期望的字节摘要")
    if digest:
        expect["sha256"] = digest
    size = _size_min(size_min)
    if size:
        expect["sizeMin"] = size
    if not expect:
        raise CriteriaError(
            "产物判据一条期望都没勾：至少要有「存在」「字节摘要」「最小字节」里的一个，"
            "否则引擎会按空期望拒收。"
        )
    return {"path": text, "expect": expect}


def artifact_statement(evidence: Mapping) -> str:
    """这一条判据在卡片上的一句人话（说清核对的是什么，不承诺结果）。"""
    evidence = dict(evidence or {})
    path = str(evidence.get("path") or "").strip() or "（未写路径）"
    expect = evidence.get("expect") or {}
    parts = []
    if expect.get("exists"):
        parts.append("确实存在")
    if expect.get("sha256"):
        parts.append("字节摘要与钉住的那份一致")
    if expect.get("sizeMin"):
        parts.append(f"不小于 {expect.get('sizeMin')} 字节")
    tail = "、".join(parts) or "按声明的期望"
    return f"产物 `{path}` {tail}（核对这一轮真的写下的那份，不跑功能检查）"


# ---------------------------------------------------------------------------
# rubric：钉住的评分规则 + 宿主注册的 judge
# ---------------------------------------------------------------------------


def rubric_evidence(judge_ref: Any, rubric_ref: Any) -> dict:
    """`rubric` 判据的 `evidence`：`{judgeRef, rubricRef, rubricSha}`。

    `rubricSha` 由 `rubricRef` **推**出来，不再是第三个输入框：store 是内容寻址的
    （`pet-store/src/blob.rs`：blob 的地址就是它字节的 sha256），而
    `service.rs::evaluate_rubric` 拿 `sha256_digest(rubric 字节)` 去比 `rubricSha`——
    两个值必然同一个。让用户手抄一遍只会多一个对不上的机会（那一条判据从此永远判不过，
    而且看起来像"评分没过"）。

    这一档收的是**已经存在**的那份 blob 的引用。人从零写一条规则走
    [`rubric_text_evidence`]：产品没有写 blob 的口子（`ipc/1` 只有 `blob.read`），
    所以文本只能交给 `goal.create` 去落盘。
    """
    judge = str(judge_ref or "").strip()
    if not judge:
        raise CriteriaError("评分规则判据要选一个宿主已注册的 judge（`judgeRef`）。")
    reference = str(rubric_ref or "").strip()
    digest = _required_digest(reference, what="评分规则的引用")
    return {"judgeRef": judge, "rubricRef": reference, "rubricSha": digest}


def rubric_text_evidence(judge_ref: Any, text: Any) -> dict:
    """`rubric` 判据的 `evidence`，规则由人**写**：`{judgeRef, rubricText}`。

    服务端把这段文本按内容寻址落成 blob，并把 `rubricRef` + `rubricSha` 回填进判据
    （`crates/pet-harness/src/goals/rubric_text.rs`）：一次往返，产品不因此拿到一个通用
    写入口。三条口径：

    * **文本原样出门**：不 trim、不规范化、不换行尾。地址是这段字节的 sha256，改一个
      换行就是另一份规则——替用户"整理"一遍等于把他钉住的那份换成另一份。
    * **摘要不在这一层**：`rubricSha` 由落盘那一次给出（与 `rubricRef` 同一个值），
      页面既不算也不算填。
    * **上限与可打印字符的判据只有一份**（Rust 侧 `RUBRIC_TEXT_MAX_BYTES` 与那条控制
      字符规则）。这里只挡"整段是空白"这一种——那是"用户没填"，不是"引擎拒收"。
      越界的文本由引擎拒，并把带数字的原话带回来（见 `goal_page._refusal_text`）。
    """
    judge = str(judge_ref or "").strip()
    if not judge:
        raise CriteriaError("评分规则判据要选一个宿主已注册的 judge（`judgeRef`）。")
    body = "" if text is None else str(text)
    if not body.strip():
        raise CriteriaError("评分规则是空的：写一句它要判什么，或者把这一档关掉。")
    return {"judgeRef": judge, RUBRIC_TEXT_KEY: body}


def rubric_statement(evidence: Mapping) -> str:
    evidence = dict(evidence or {})
    judge = str(evidence.get("judgeRef") or "").strip() or "（未写 judge）"
    reference = str(evidence.get("rubricRef") or "").strip()
    if reference:
        return f"独立评分规则 `{judge}` 按钉住的那份规则判 `{reference}`（判它的是独立进程）"
    if evidence.get(RUBRIC_TEXT_KEY):
        return (
            f"独立评分规则 `{judge}` 按你写的这份规则判"
            "（提交时按内容寻址固定下来，判它的是独立进程）"
        )
    return f"独立评分规则 `{judge}`（还没写规则内容）"


def rubric_refs(acceptance: Any) -> dict:
    """回执里每条评分规则判据现在钉住的地址（`criterionId` → `sha256:…`）。

    建完之后"拿到 ref"就是读这一份：它是**服务端落盘那一次**回填进判据的地址，不是页面
    自己算的。没有评分规则判据（或还没落盘）时返回空字典。
    """
    criteria = (acceptance or {}).get("criteria") if isinstance(acceptance, Mapping) else None
    found = {}
    for row in criteria or []:
        if not isinstance(row, Mapping) or row.get("kind") != KIND_RUBRIC:
            continue
        evidence = row.get("evidence")
        if not isinstance(evidence, Mapping):
            continue
        reference = str(evidence.get("rubricRef") or "").strip()
        if reference:
            found[str(row.get("id") or "")] = reference
    return found


# ---------------------------------------------------------------------------
# 两条判据（形状校验与 statement 的默认值都在这里）
# ---------------------------------------------------------------------------


def _validate_evidence(kind: str, evidence: Any) -> dict:
    if not isinstance(evidence, Mapping):
        raise CriteriaError(f"{kind} 判据的 evidence 要是一个对象。")
    payload = dict(evidence)
    if kind == KIND_ARTIFACT:
        if not str(payload.get("path") or "").strip():
            raise CriteriaError("产物判据缺 `path`。")
        expect = payload.get("expect")
        if not isinstance(expect, Mapping) or not expect:
            raise CriteriaError("产物判据的 `expect` 要是一个非空对象。")
        unknown = [str(key) for key in expect if key not in ARTIFACT_EXPECT_KEYS]
        if unknown:
            raise CriteriaError(
                f"产物期望里这几个键引擎不认：{'、'.join(unknown)}（只认 "
                f"{'、'.join(ARTIFACT_EXPECT_KEYS)}）。"
            )
        if "exists" in expect and expect["exists"] is not True:
            raise CriteriaError("产物期望里的 `exists` 只能是 true（写了这条就是要它存在）。")
        if "sha256" in expect and not is_digest(expect["sha256"]):
            raise CriteriaError("产物期望里的 `sha256` 要写成 " + DIGEST_PREFIX + "<64 位小写十六进制>。")
        if "sizeMin" in expect:
            size = expect["sizeMin"]
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                raise CriteriaError("产物期望里的 `sizeMin` 要是一个正整数。")
        return payload
    if kind == KIND_RUBRIC:
        if not str(payload.get("judgeRef") or "").strip():
            raise CriteriaError("评分规则判据缺 `judgeRef`。")
        if payload.get(RUBRIC_TEXT_KEY) is not None:
            # 人写的那一档：文本原样带上，摘要由服务端落盘时回填。
            if payload.get("rubricRef") or payload.get("rubricSha"):
                raise CriteriaError(
                    "评分规则只能给一样：要么是它的文本（由引擎落盘），"
                    "要么是已经落盘的那份的引用。"
                )
            if not str(payload.get(RUBRIC_TEXT_KEY)).strip():
                raise CriteriaError("评分规则是空的：写一句它要判什么，或者把这一档关掉。")
            return payload
        if not str(payload.get("rubricRef") or "").strip():
            raise CriteriaError("评分规则判据缺 `rubricRef`。")
        if not is_digest(payload.get("rubricSha")):
            raise CriteriaError(
                "评分规则判据的 `rubricSha` 要是 " + DIGEST_PREFIX + "<64 位小写十六进制>"
                "（用 `rubric_evidence` 由 `rubricRef` 推，不要手抄）。"
            )
        return payload
    raise CriteriaError(f"这里不造 {kind} 判据。")


def artifact_criterion(evidence: Mapping, *, statement: str = "",
                       criterion_id: str = "artifact:acceptance",
                       required: bool = True) -> dict:
    payload = _validate_evidence(KIND_ARTIFACT, evidence)
    return {
        "id": str(criterion_id),
        "statement": str(statement or "").strip() or artifact_statement(payload),
        "required": bool(required),
        "kind": KIND_ARTIFACT,
        "evidence": payload,
        "independence": INDEPENDENCE_MACHINE,
    }


def rubric_criterion(evidence: Mapping, *, statement: str = "",
                     criterion_id: str = "rubric:acceptance",
                     required: bool = True) -> dict:
    payload = _validate_evidence(KIND_RUBRIC, evidence)
    return {
        "id": str(criterion_id),
        "statement": str(statement or "").strip() or rubric_statement(payload),
        "required": bool(required),
        "kind": KIND_RUBRIC,
        "evidence": payload,
        "independence": INDEPENDENCE_MACHINE,
    }


# ---------------------------------------------------------------------------
# 宿主的评分规则注册表
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JudgeStatus:
    """一条 judge 现在能不能判。`registered` 为假 = 不可用（`next_step` 说下一步做什么）。"""

    reference: str
    registered: bool
    detail: str
    next_step: str = ""

    def caption(self) -> str:
        """界面上那一句：能用就说到哪读到的，不能用就具名 + 给下一步。"""
        if self.registered:
            return self.detail
        return f"{UNAVAILABLE_PREFIX}：{self.detail}{self.next_step}"


@dataclass(frozen=True)
class JudgeRegistry:
    """宿主注册表的一份读数。

    `problem` 非空 = **读不到**（与"读了、但一条都没注册"是两件事：
    `problem="" and not entries` 才是后者）。两者在界面上说的话不同——这正是这一页
    在别处一直守着的那条规矩（读不到 ≠ 没有）。
    """

    root: Path | None = None
    entries: dict = field(default_factory=dict)
    problem: str = ""

    def path(self) -> Path | None:
        return None if self.root is None else Path(self.root) / JUDGE_REGISTRY_NAME

    def location(self) -> str:
        found = self.path()
        return str(found) if found is not None else "（不知道路径）"

    def readable(self) -> bool:
        return not self.problem

    def names(self) -> list[str]:
        return sorted(self.entries)

    def status(self, reference: Any) -> JudgeStatus:
        found = str(reference or "").strip()
        if self.root is None:
            # 拿不到 store 目录：这是"不知道"，不是"没注册"。store 的位置只有一处判据
            # （`harness_session.harness_root`：`<config.dir>/harness/store`）。
            detail = "这一屏拿不到 Harness 的 store 目录（宿主的 config 读不到），判不了 judge 有没有注册"
            return JudgeStatus(
                found, False, f"{detail}。",
                "从面板里打开「AI 与助手」这一窗（这一页沿控件树向宿主取 config），"
                "store 在 <配置目录>/harness/store 下。",
            )
        location = self.location()
        if not found:
            # 还没有可选的 judge：注册表读不到与"读了但一条都没注册"分成两句。
            detail = (
                f"读不到宿主的评分规则注册表（{self.problem}）" if self.problem
                else f"还没有可选的 judge（读自 {location}，宿主一条都没注册）"
            )
            step = (
                _REGISTRY_NEXT_STEP.format(path=location) if self.problem
                else _ADD_JUDGE_NEXT_STEP.format(path=location, ref="judge:你的名字")
            )
            return JudgeStatus("", False, f"{detail}。", step)
        if self.problem:
            return JudgeStatus(
                found, False, f"读不到宿主的评分规则注册表（{self.problem}）：",
                _REGISTRY_NEXT_STEP.format(path=location),
            )
        spec = self.entries.get(found)
        if spec is None:
            return JudgeStatus(
                found, False, f"宿主没注册 {found}（读自 {location}）。",
                _ADD_JUDGE_NEXT_STEP.format(path=location, ref=found),
            )
        why = _judge_problem(spec)
        if why:
            return JudgeStatus(
                found, False, f"{found} 登记了，但这台机器上跑不起来：{why}。",
                _FIX_JUDGE_NEXT_STEP.format(path=location),
            )
        return JudgeStatus(found, True, f"已注册：{found}（读自 {location}）", "")


def _judge_problem(spec: Any) -> str:
    """与 `goals/process_judge.rs` 同一条判据：跑不起来的 judge 与没登记一样不能用。"""
    if not isinstance(spec, Mapping):
        return "这一条不是一个对象"
    command = spec.get("command")
    if (not isinstance(command, list) or not command
            or any(not isinstance(item, str) or not item for item in command)):
        return "`command` 要是一个非空字符串数组"
    if not Path(str(command[0])).is_absolute():
        return "`command` 首项要写绝对路径（引擎只接受绝对的可执行文件）"
    for name, ceiling in (
        ("timeoutMs", JUDGE_TIMEOUT_MS_MAX),
        ("maxOutputBytes", JUDGE_MAX_OUTPUT_BYTES_MAX),
    ):
        value = spec.get(name)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > ceiling:
            return f"`{name}` 要在 1～{ceiling} 之间"
    return ""


def host_judges(store_root: Any) -> JudgeRegistry:
    """读一份宿主注册表；读不到就把原因留住，**不**当成"一条都没注册"。"""
    if store_root is None:
        return JudgeRegistry(None, {}, "这一屏拿不到 Harness 的 store 目录")
    root = Path(store_root)
    path = root / JUDGE_REGISTRY_NAME
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return JudgeRegistry(root, {}, f"{path}（文件不存在）")
    except OSError as error:
        return JudgeRegistry(root, {}, f"{path}（{error}）")
    try:
        payload = json.loads(raw)
    except ValueError as error:
        return JudgeRegistry(root, {}, f"{path}（不是合法 JSON：{error}）")
    if not isinstance(payload, Mapping):
        return JudgeRegistry(
            root, {}, f'{path}（要是一个对象：{{"judge:名字": {{...}}}}）'
        )
    return JudgeRegistry(root, {str(key): value for key, value in payload.items()}, "")


#: 控件树上认宿主的两个钩子：公开的 `config`，与会话窗口上那个 `_config`
#: （`ai_settings.AiSettingsWindow`）。名字带下划线的那个是**既有宿主钩子**，
#: 与 `ai_settings_entry.host_of` 认 `_config_link` / `_harness_lane` 同一套办法——
#: 面板与那扇窗的行数预算都是 0，页面拿配置只能沿控件树问，不能让它们多传一个参数。
HOST_CONFIG_HOOKS = ("config", "_config")


def find_store_root(widget: Any) -> Path | None:
    """沿控件树找到 `config`，返回 Harness 的 store 根；找不到就是 `None`（不编一个）。"""
    node = widget
    for _ in range(64):
        if node is None:
            break
        for hook in HOST_CONFIG_HOOKS:
            try:
                config = getattr(node, hook, None)
            except Exception:  # noqa: BLE001 - 属性读不出来就当它不是宿主
                continue
            if config is None:
                continue
            root = _store_root_of(config)
            if root is not None:
                return root
        parent = getattr(node, "parentWidget", None)
        node = parent() if callable(parent) else None
    return None


def _store_root_of(config: Any) -> Path | None:
    """`config` → store 根。位置只有一处判据：`harness_session.harness_root`。"""
    try:
        from . import harness_session

        return Path(harness_session.harness_root(config))
    except Exception:  # noqa: BLE001 - 读不出来 = 这一屏不知道在哪，不是"没有 store"
        return None


def artifact_scope_text() -> str:
    """产物档收口那一句（**唯一一份**在 `harness_lane.ARTIFACT_SCOPE_TEXT`，W58）。

    读不到那一份就返回空串：少说一句，也不在这里写第二句近义话。
    """
    try:
        from . import harness_lane
    except Exception:  # noqa: BLE001 - 拿不到那一份不是"没有这句话"
        return ""
    return str(getattr(harness_lane, "ARTIFACT_SCOPE_TEXT", "") or "")
