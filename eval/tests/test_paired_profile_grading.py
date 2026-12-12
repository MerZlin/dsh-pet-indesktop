"""The two files D9 was missing: the arm profile and the external grader directory.

`eval/paired.py` and `eval/suites/dim-paired.json` existed; `eval/profiles/paired.json` and
`eval/grading/` did not, so the four-file shape the design (FEIYU §16.5) asks for was two
files short and every run refused. This file fixes in place that those two now exist, that
they are **read by the runner** rather than merely present, and that the three ways they can
be wrong say something a reader can act on:

* a profile missing a field names the field (`test_a_profile_without_*`);
* a profile naming a path that is not there names the path
  (`test_a_profile_pointing_at_*`);
* a grader whose verdict is not the declared shape is `infra` with the reason, never a pass
  (`test_a_verdict_that_is_*`, `test_a_verifier_that_writes_*`).

Plus the two facts the profile exists to express: a complete profile of an arm this machine
does not have is *valid* but not *runnable* (`test_the_shipped_profile_*`), and both arms of
a real run are graded by the **same script in `eval/grading/`**
(`test_both_arms_are_graded_by_the_shipped_grader`).

Every arm here is a local python script under `tmp_path`: no dim, no network, no credential.
What is under test is the config surface and the verdict contract — a test that needed the
other system installed to check "did the profile load" would be red on every machine that
has not installed it, which is every machine today.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval import core, paired, pool, verify

EVAL = pool.EVAL_ROOT
SHIPPED_PROFILE = EVAL / "profiles" / "paired.json"
SHIPPED_GRADING = EVAL / "grading"

#: An arm that leaves an answer and an attempt ledger behind, `--answer` selecting whether
#: the answer covers the chain's criterion (that is what the shipped grader reads).
FAKE_ARM = '''\
import argparse, json, pathlib

parser = argparse.ArgumentParser()
parser.add_argument("--artifact", required=True)
parser.add_argument("--answer", default="the answer")
args = parser.parse_args()

artifact = pathlib.Path(args.artifact)
artifact.mkdir(parents=True, exist_ok=True)
(artifact / "answer.txt").write_text(args.answer, encoding="utf-8")
with (artifact / "attempts.jsonl").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"attempt": 0}) + "\\n")
'''

#: A grader that writes whatever the test tells it to — including nothing at all.
FAKE_VERDICT_WRITER = '''\
import argparse, pathlib

parser = argparse.ArgumentParser()
parser.add_argument("--artifact", required=True)
parser.add_argument("--criteria", required=True)
parser.add_argument("--out", required=True)
parser.add_argument("--write", default="")
args = parser.parse_args()
if args.write == "nothing":
    raise SystemExit(0)
pathlib.Path(args.out).write_text(args.write, encoding="utf-8")
'''


# --------------------------------------------------------------------------- fixtures
def arm(tmp_path: Path, name: str, answer: str = "the answer") -> dict:
    system = tmp_path / f"{name}.py"
    system.write_text(FAKE_ARM, encoding="utf-8")
    return {"label": f"{name} fixture", "script": str(system),
            "args": ["--artifact", "{artifact}", "--answer", answer]}


def profile(tmp_path: Path, *, baseline=None, candidate=None, **extra) -> dict:
    document = {
        "profileId": "test-paired",
        "specVersion": paired.PAIRED_VERSION,
        "systems": {"baseline": baseline if baseline is not None else arm(tmp_path, "baseline"),
                    "candidate": candidate if candidate is not None
                    else arm(tmp_path, "candidate")},
    }
    document.update(extra)
    return document


def grading_block(*, root=None) -> dict:
    root = Path(root or SHIPPED_GRADING)
    return {"verifierRoot": str(root), "manifest": str(root / "manifest.json")}


def suite(tmp_path: Path, *, profile_doc=None, grading=None, chains=None,
          profile_path=None, **extra) -> Path:
    """A runnable suite: the profile names the arms, `grading` names the judge."""
    if profile_doc is not None:
        profile_path = tmp_path / "profile.json"
        core.write_json(profile_path, profile_doc)
    document = {
        "pairedId": "test-profile-grading",
        "specVersion": paired.PAIRED_VERSION,
        "repeats": 1,
        "profile": str(profile_path),
        "grading": grading if grading is not None else grading_block(),
        "chains": chains if chains is not None else [chain("c1")],
    }
    document.update(extra)
    path = tmp_path / "suite.json"
    core.write_json(path, document)
    return path


def chain(chain_id: str, **overrides) -> dict:
    entry = {"chainId": chain_id, "task": f"do {chain_id}",
             "criteria": ["the answer"], "attemptCeiling": 4, "wallClockMs": 20000}
    entry.update(overrides)
    return entry


def run(tmp_path: Path, suite_path: Path, *, name: str = "out", **kwargs) -> dict:
    return paired.run_paired(suite_path, out_dir=tmp_path / name, **kwargs)


# ------------------------------------------------------------------- the shipped profile
def test_the_shipped_profile_is_complete_but_says_the_other_arm_is_not_installed() -> None:
    """完整 ≠ 本机装好了：validate 绿，run 以 arm-not-installed 点名拒绝。

    这两件事必须分开表达。留 `待填` 会让整份 manifest 被判成模板（placeholder-task），
    连 candidate 那一臂能不能起都验不了；`installed: false` 说的是"配置齐了、机器上没有"。
    """
    document = core.read_json(SHIPPED_PROFILE)
    assert paired.validate_profile(document) == []
    assert paired.placeholders(document) == [], "profile 里不许再有 `待填`"
    missing = paired.missing_arms(document)
    assert [item["system"] for item in missing] == ["baseline"], missing
    assert missing[0]["path"], "拒绝时必须点名它想启动的那个路径"

    candidate = document["systems"]["candidate"]
    assert "lanes/paired/run_arm.py" in json.dumps(candidate), (
        "candidate 这一臂必须接到本仓真实的 driver 上，不能也是占位")
    assert candidate.get("installed", True) is True


def test_a_suite_that_names_the_shipped_profile_refuses_to_run_it(tmp_path, capsys) -> None:
    """`run` 的拒绝理由必须点名是哪一臂、哪个路径，而不是一句「跑不起来」。

    `validate` 与 `run` 说的必须是同一件事的两半：schema 没问题（exit 0），但因为那一臂
    本机没装，`runnable` 是 false、`run` 是 2 并以 `arm-not-installed` 点名。
    """
    path = suite(tmp_path, profile_path=SHIPPED_PROFILE)
    assert paired.main(["validate", "--manifest", str(path)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["problems"] == []
    assert payload["notInstalled"] == ["baseline"], payload
    assert payload["runnable"] is False, "本机没装那一臂时 validate 不许说它跑得起来"

    with pytest.raises(paired.PairedError) as error:
        paired.run_paired(path, out_dir=tmp_path / "never")
    message = str(error.value)
    assert "arm-not-installed" in message, message
    assert "baseline" in message and "dim.exe" in message, message
    assert paired.main(["run", "--manifest", str(path), "--out", str(tmp_path / "no")]) == 2


# ---------------------------------------------------------------------- profile failures
def test_a_profile_without_an_id_or_an_arm_names_what_is_missing(tmp_path) -> None:
    document = profile(tmp_path)
    del document["profileId"]
    problems = paired.validate_profile(document)
    assert any("profileId" in problem for problem in problems), problems

    document = profile(tmp_path)
    del document["systems"]["candidate"]
    problems = paired.validate_profile(document)
    assert any("candidate" in problem for problem in problems), problems

    document = profile(tmp_path)
    document["systems"]["baseline"] = {"label": "no launch at all"}
    problems = paired.validate_profile(document)
    assert any("command" in problem and "script" in problem for problem in problems), problems


def test_a_profile_pointing_at_a_path_that_is_not_there_names_the_path(tmp_path) -> None:
    """三种失败里的第二种：路径不存在。它必须是**一句点名**，不是一次启动失败。"""
    ghost = tmp_path / "nowhere" / "dim.exe"
    document = profile(tmp_path, baseline={"label": "dim", "command": [str(ghost)]})
    problems = paired.validate_profile(document)
    assert any("does not exist" in problem and str(ghost) in problem
               for problem in problems), problems

    written = tmp_path / "profile.json"
    core.write_json(written, document)
    with pytest.raises(paired.PairedError) as error:
        paired.read_profile(written)
    assert str(ghost) in str(error.value)


def test_an_arm_declared_installed_false_may_name_a_path_that_is_not_there(tmp_path) -> None:
    """反过来：声明"本机没装"的臂，路径不存在不是配置缺陷（否则 profile 永远红）。"""
    ghost = tmp_path / "nowhere" / "dim.exe"
    document = profile(tmp_path, baseline={"label": "dim", "installed": False,
                                           "command": [str(ghost)]})
    assert paired.validate_profile(document) == []
    assert [item["path"] for item in paired.missing_arms(document)] == [str(ghost)]


def test_a_suite_and_its_profile_may_not_both_declare_the_same_arms(tmp_path) -> None:
    """两个来源说同一件事是歧义，不是"后一个覆盖前一个"。"""
    path = suite(tmp_path, profile_doc=profile(tmp_path))
    document = core.read_json(path)
    document["systems"] = {"baseline": arm(tmp_path, "b2"), "candidate": arm(tmp_path, "c2")}
    core.write_json(path, document)
    with pytest.raises(paired.PairedError) as error:
        paired.load_manifest(path)
    assert "both `systems` and `profile`" in str(error.value)


# ---------------------------------------------------------------------- grading failures
def test_a_grading_manifest_missing_its_contract_or_default_is_refused(tmp_path) -> None:
    document = core.read_json(SHIPPED_GRADING / "manifest.json")
    assert paired.validate_grading(document, root=SHIPPED_GRADING) == []

    broken = dict(document)
    broken["contract"] = "CONTRACT-THAT-IS-NOT-THERE.md"
    problems = paired.validate_grading(broken, root=SHIPPED_GRADING)
    assert any("CONTRACT-THAT-IS-NOT-THERE.md" in problem for problem in problems), problems

    broken = dict(document)
    del broken["contract"]
    problems = paired.validate_grading(broken, root=SHIPPED_GRADING)
    assert any("contract" in problem for problem in problems), problems

    broken = dict(document)
    broken["default"] = "nobody-wrote-this"
    problems = paired.validate_grading(broken, root=SHIPPED_GRADING)
    assert any("nobody-wrote-this" in problem for problem in problems), problems

    broken = dict(document)
    broken["gradingVersion"] = "eval-grading-9999"
    problems = paired.validate_grading(broken, root=SHIPPED_GRADING)
    assert any("eval-grading-9999" in problem for problem in problems), problems


def test_a_grading_manifest_naming_a_verifier_script_that_is_not_there_names_it(
        tmp_path) -> None:
    """第三种失败的同族：契约文件在、声明的 verifier 不在。"""
    root = tmp_path / "grading"
    (root / "verifiers").mkdir(parents=True)
    (root / "README.md").write_text("contract\n", encoding="utf-8")
    document = {"gradingVersion": paired.GRADING_VERSION, "contract": "README.md",
                "default": "ghost",
                "verifiers": {"ghost": {"script": "verifiers/ghost.py"}}}
    problems = paired.validate_grading(document, root=root)
    assert any("verifiers/ghost.py" in problem and "does not exist" in problem
               for problem in problems), problems


# ------------------------------------------------------ the example grader really grades
def test_both_arms_are_graded_by_the_shipped_grader(tmp_path) -> None:
    """一份 suite 点名 profile + grading ⇒ 两个臂由**同一个** eval/grading/ 脚本判。

    这里故意让一个臂答对、一个臂答错：判分来自 `criteria_lines.py` 的 JSON（不是 runner
    自己算的），答错那臂的 outcome 必须是 `failed`（failureClass `task`）而不是别的。
    """
    document = profile(tmp_path, candidate=arm(tmp_path, "candidate", answer="the answer"),
                       baseline=arm(tmp_path, "baseline", answer="something else"))
    path = suite(tmp_path, profile_doc=document)
    result = run(tmp_path, path)

    graders = {row["verifierStatus"] for row in result["runs"]}
    assert graders == {verify.PASS, verify.FAIL}, result["runs"]
    by_system = {row["system"]: row for row in result["runs"]}
    assert by_system["candidate"]["outcome"] == "passed"
    assert by_system["baseline"]["outcome"] == "failed"
    assert by_system["baseline"]["failureClass"] == "task"
    assert by_system["baseline"]["failedCriteria"] == ["the answer"]
    assert "判据" in (by_system["baseline"]["reason"] or ""), by_system["baseline"]["reason"]
    # 判分逻辑不在 runner 里：verdict 是那个进程写下的文件，runner 只是读它
    written = json.loads(Path(by_system["baseline"]["verifier"]["verdictPath"]).read_text(
        encoding="utf-8"))
    assert written["status"] == "fail" and written["failedCriteria"] == ["the answer"], written
    assert result["verifier"]["grading"] == "criteria-lines"
    assert result["sources"]["profilePath"]["sha256"] == core.sha256_file(
        tmp_path / "profile.json")
    assert result["sources"]["gradingPath"]["sha256"] == core.sha256_file(
        SHIPPED_GRADING / "manifest.json")


def test_a_verifier_that_writes_nothing_lands_as_infra_not_as_a_failed_answer(
        tmp_path) -> None:
    """判分面坏了 ≠ 系统答错了：没有 verdict 文件的那一臂记 infra，理由点名文件。"""
    root = tmp_path / "grading"
    (root / "verifiers").mkdir(parents=True)
    (root / "README.md").write_text("contract\n", encoding="utf-8")
    writer = tmp_path / "writer.py"
    writer.write_text(FAKE_VERDICT_WRITER, encoding="utf-8")
    core.write_json(root / "manifest.json", {
        "gradingVersion": paired.GRADING_VERSION, "contract": "README.md", "default": "silent",
        "verifiers": {"silent": {"script": str(writer),
                                 "args": ["--artifact", "{artifact}", "--criteria", "{criteria}",
                                          "--out", "{verdict}", "--write", "nothing"]}}})
    path = suite(tmp_path, profile_doc=profile(tmp_path), grading=grading_block(root=root))
    result = run(tmp_path, path)
    for row in result["runs"]:
        assert row["outcome"] == "infra", row
        assert row["failureClass"] == "infra"
        assert "wrote no verdict.json" in row["reason"], row["reason"]


def test_a_verdict_that_is_not_the_declared_shape_is_readable_and_never_a_pass(
        tmp_path) -> None:
    """非结构化 verdict 的三种形状：不是 JSON / 是 JSON 但不是对象 / status 认不出。"""
    writer = tmp_path / "writer.py"
    writer.write_text(FAKE_VERDICT_WRITER, encoding="utf-8")
    arms = profile(tmp_path)

    def judge(written: str, *, name: str) -> dict:
        case = tmp_path / name
        root = case / "grading"
        (root / "verifiers").mkdir(parents=True)
        (root / "README.md").write_text("contract\n", encoding="utf-8")
        core.write_json(root / "manifest.json", {
            "gradingVersion": paired.GRADING_VERSION, "contract": "README.md",
            "default": "writer",
            "verifiers": {"writer": {
                "script": str(writer),
                "args": ["--artifact", "{artifact}", "--criteria", "{criteria}",
                         "--out", "{verdict}", "--write", written]}}})
        path = suite(case, profile_doc=arms, grading=grading_block(root=root))
        return run(case, path)["runs"][0]

    # ① 根本不是 JSON
    row = judge("not json at all", name="not-json")
    assert row["verifierStatus"] == verify.INFRA
    assert "not JSON" in row["reason"], row["reason"]

    # ② 是 JSON，但不是一个对象（一个数组 / 一个字符串都不是 verdict）
    row = judge('["pass"]', name="not-object")
    assert row["verifierStatus"] == verify.INFRA
    assert "not a JSON object" in row["reason"], row["reason"]

    # ③ status 认不出：不许当通过（verify.normalize_status 把认不出的一律落成 fail）
    row = judge('{"status": "totally-fine", "reason": "trust me"}', name="unknown-status")
    assert row["verifierStatus"] == verify.FAIL, row["verifierStatus"]
    assert row["outcome"] == "failed", row
