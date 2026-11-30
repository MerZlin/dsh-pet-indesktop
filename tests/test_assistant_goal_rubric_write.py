# -*- coding: utf-8 -*-
"""W69-F1：真 `pet-harness` 进程上的**评分规则写路径**（产品 ↔ 引擎的字段对齐）。

W61 那一档只收一个"已经存在于 store 里的 blob 的摘要"，而产品侧没有写 blob 的口子
（`ipc/1` 只有 `blob.read`）⇒「配一条评分规则」走不完。现在产品发的是**人写的文本**
（`goal_criteria.rubric_text_evidence`：`{judgeRef, rubricText}`），引擎把它落成内容
寻址的 blob 并回填 `rubricRef`/`rubricSha`
（`crates/pet-harness/src/goals/rubric_text.rs`）。

这一份用例不 mock 两端中的任何一端：真 Rust 进程、真 store、真的握手；断言的是三件
机器事实——地址就是那段字节的 sha256、同一份文本两次是同一个地址、回执里钉住的 ref
与 `goal.read` 读到的一致。字段名两边各有一处（Python 的 `RUBRIC_TEXT_KEY` 与 Rust 的
`RUBRIC_TEXT_FIELD`），只有真跑一次才能证明它们没有分叉。
"""

from __future__ import annotations

import hashlib

import pytest

from pet.assistant import goal_attest, goal_criteria
from pet.harness_client import HarnessClient, HarnessRpcError

from tests.test_harness_client_support import (
    child_env,
    harness_binary,
    isolated,
    write_script,
)

HARNESS_BINARY = harness_binary()
pytestmark = pytest.mark.skipif(
    HARNESS_BINARY is None, reason="pet-harness is not built on this machine"
)

#: 一句正常人会写的规则：带换行（地址是这段字节的摘要，换行也算）。
RULE = "1. 报告里有结论\n2. 结论引用了实测数字\n"

#: 宿主注册的 judge（这一段不跑 judge，只说得出"要哪一条"）。
JUDGE_REF = "judge:independent"


class _Link:
    """产品里那条连接的形状：`.client()` 返回已握手的客户端。

    `goal_attest.connection_identity` 只认这种形状（它**不**自己发起握手：没连上就是
    "那一维读不到"）。这一份用例因此也走这条路，而不是另造一个身份——身份从哪来是产品
    的事实，不该在测试里换一种取法。
    """

    def __init__(self, client):
        self._client = client

    def client(self):
        return self._client

    def call(self, method, params=None):
        return self._client.call(method, params)


def _require_rubric_write(client) -> None:
    """这个二进制有没有 W69-F1 那条写路径；没有就**具名跳过**，不假装通过。

    探针是一次**注定被拒**的提交：带 `rubricText` 但不带 `identity`。新引擎按
    `rubric_identity_required` 拒（身份检查在落盘之前，所以不写任何字节、不建任何目标）；
    旧引擎对这一格的唯一回答是 `InvalidParams: acceptance: criterion … is missing
    rubricRef`（它要求一个已存在的 blob 摘要）。只放行"这台机器上的二进制比这条用例旧"
    这一种情况，并把它说出来；别的意外答案照常判红。
    """
    try:
        probe = client.call(
            "goal.create",
            {
                "objective": "probe:rubric-text",
                "acceptance": {"mode": "all", "criteria": [{
                    "id": "rubric:probe",
                    "statement": "probe",
                    "required": True,
                    "kind": "rubric",
                    "evidence": {"judgeRef": JUDGE_REF, goal_criteria.RUBRIC_TEXT_KEY: "probe"},
                    "independence": "machine",
                }]},
                "confirmedBy": "user_clicked_continue_until_done",
                "mutationId": "goal-create:probe",
            },
        )
    except HarnessRpcError as error:
        if "missing rubricRef" in str(error):
            pytest.skip(
                "这台机器上的 pet-harness 是 W69-F1 之前的构建（只收已存在的 rubricRef）："
                f"{error}。重建 `cargo build --release -p pet-harness` 后这条用例自动生效。"
            )
        raise
    if probe.get("reason") != "rubric_identity_required":
        raise AssertionError(f"探针得到了意外的回答：{probe}")


def _create(link, objective: str, rule: str, mutation: str) -> dict:
    """产品这一侧**原样**用 `goal_criteria` 造形状、用 `goal_attest` 造身份。"""
    evidence = goal_criteria.rubric_text_evidence(JUDGE_REF, rule)
    identity = goal_attest.connection_identity(link, session_id="session:goal-rubric")
    return link.call(
        "goal.create",
        {
            "objective": objective,
            "acceptance": {
                "mode": "all",
                "criteria": [goal_criteria.rubric_criterion(evidence)],
            },
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": mutation,
            "identity": identity,
        },
    )


def test_the_real_engine_lands_the_rule_text_and_answers_with_its_address(tmp_path):
    with isolated(tmp_path):
        root = tmp_path / "root"
        client = HarnessClient.open_stdio(
            str(root),
            env=child_env(tmp_path),
            script=str(write_script(tmp_path, [])),
            # 目标记录要求 `workspaceId` 非空（`GoalRecord::create`）：`serve` 的缺省
            # 工作区是空串，所以这一份显式给它一个。
            extra_args=["--workspace-id", "workspace:goal-rubric-e2e"],
        )
        try:
            _require_rubric_write(client)
            link = _Link(client)
            reply = _create(link, "把报告写完", RULE, "goal-create:rubric-e2e")
            assert reply.get("accepted") is True, reply
            criterion = reply["acceptance"]["criteria"][0]
            evidence = criterion["evidence"]
            expected = "sha256:" + hashlib.sha256(RULE.encode("utf-8")).hexdigest()
            assert evidence["rubricRef"] == expected, (
                "地址就是那段字节（UTF-8）的 sha256 —— `service.rs` 判的时候拿同一份字节再算一次"
            )
            assert evidence["rubricSha"] == evidence["rubricRef"], (
                "两个值是同一份落地的地址；让用户手抄一个只会多一个对不上的机会"
            )
            assert goal_criteria.RUBRIC_TEXT_KEY not in evidence, (
                "落盘之后判据里只有地址，不留第二份文本副本"
            )
            assert criterion["independence"] == "machine"

            # 同一份文本、另一条目标：同一个地址（内容寻址 = 幂等，不是第二份拷贝）。
            again = _create(link, "再把报告写完", RULE, "goal-create:rubric-e2e-2")
            assert again.get("accepted") is True, again
            assert again["acceptance"]["criteria"][0]["evidence"]["rubricRef"] == expected

            # 回执与读回来的记录是同一份事实。
            read = client.call("goal.read", {"goalId": again["goalId"]})
            row = read["acceptance"]["criteria"][0]["evidence"]
            assert row["rubricRef"] == expected and row["rubricSha"] == expected
        finally:
            client.close()


def test_a_different_rule_is_a_different_address(tmp_path):
    """改一个字就是另一份规则：钉住的那份不会被后来的编辑顶掉。"""
    with isolated(tmp_path):
        root = tmp_path / "root"
        client = HarnessClient.open_stdio(
            str(root),
            env=child_env(tmp_path),
            script=str(write_script(tmp_path, [])),
            # 目标记录要求 `workspaceId` 非空（`GoalRecord::create`）：`serve` 的缺省
            # 工作区是空串，所以这一份显式给它一个。
            extra_args=["--workspace-id", "workspace:goal-rubric-e2e"],
        )
        try:
            _require_rubric_write(client)
            link = _Link(client)
            first = _create(link, "把报告写完", RULE, "goal-create:rubric-a")
            second = _create(link, "把报告写完二", RULE + "3. 有复现命令\n", "goal-create:rubric-b")
            left = first["acceptance"]["criteria"][0]["evidence"]["rubricRef"]
            right = second["acceptance"]["criteria"][0]["evidence"]["rubricRef"]
            assert left != right
        finally:
            client.close()


def test_the_engine_refuses_a_blank_rule_with_its_own_word(tmp_path):
    """空白规则由**引擎**拒（页面那一层只挡"没填"），拒绝词可读且是独立的一个词。

    这里的判据是手写的：`goal_criteria` 会把全空白的文本当场拒掉（那是"用户没填"），
    而这条用例要问的是**引擎**在收到空白文本时怎么说（另一个客户端的形状）。
    """
    with isolated(tmp_path):
        root = tmp_path / "root"
        client = HarnessClient.open_stdio(
            str(root),
            env=child_env(tmp_path),
            script=str(write_script(tmp_path, [])),
            # 目标记录要求 `workspaceId` 非空（`GoalRecord::create`）：`serve` 的缺省
            # 工作区是空串，所以这一份显式给它一个。
            extra_args=["--workspace-id", "workspace:goal-rubric-e2e"],
        )
        try:
            _require_rubric_write(client)
            link = _Link(client)
            reply = client.call(
                "goal.create",
                {
                    "objective": "留空",
                    "acceptance": {"mode": "all", "criteria": [{
                        "id": "rubric:acceptance",
                        "statement": "独立评分规则判过",
                        "required": True,
                        "kind": "rubric",
                        "evidence": {"judgeRef": JUDGE_REF,
                                     goal_criteria.RUBRIC_TEXT_KEY: "   \n\t"},
                        "independence": "machine",
                    }]},
                    "confirmedBy": "user_clicked_continue_until_done",
                    "mutationId": "goal-create:rubric-blank",
                    "identity": goal_attest.connection_identity(
                        link, session_id="session:goal-rubric"
                    ),
                },
            )
            assert reply.get("accepted") is False, reply
            assert reply.get("reason") == "rubric_text_empty", reply
            assert str(reply.get("detail") or "").strip(), "拒绝要给一句能读的话"
        finally:
            client.close()
