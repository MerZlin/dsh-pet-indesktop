# -*- coding: utf-8 -*-
"""写授权三档的**接线**（2026-10-31，P7 第二批）。

上一批（`docs/PR-REPORT-WRITE-TRUST-2026-10-31.md`）把**内核**做完了
（`exec_trust.WRITE_TRUST_TABLE` / `write_decision()` + `agent_write.WriteAuthorizer`），
可是两个真实装配点没把 `trust` / `confirmer` / `record_dir` 传进去，所以那一层对用户
完全没生效。本文件钉的是**接线**，不是授权策略本身（策略在 `tests/test_write_trust.py`）：

1. **两个装配点真的传**：`agent_tools.build_registry`（聊天/助手/角色扮演的真实派发）
   与 `scheduler.runtime._build_registry`（定时任务）都把三个面传进 `write_tools`，
   而且取值来自**同一个 helper**（不许两处各拼一套）。判据是"档位提供者真的被调用过"：
   用例不动 `write_tools`，只把最外层的接线值换成可观测替身。
2. **默认行为逐调用不变**：今天档位恒为 `always`（= 引入写授权之前），新建与覆盖都
   **不问**、也不写任何记录文件；把 `chat_agent_exec_trust_mode` 拨到 `always` **也不改**
   写授权（这是本批的裁决，理由见报告 §4）。
3. **无确认面 fail-closed**：`confirm` / `workspace` 档下需要确认的那一次，聊天侧与
   调度侧都拒（原因码 `no_surface`），文件一个字节没动，理由可读。
4. **不双重拒绝**：外层 `destructive_refusal` 与内层写授权永远只有一句。
5. **`fs_undo` 不经授权层**：任何档位都不问、都成功（与上一批逐字节一致）。

原则同 `pet/chat/exec_trust.py`：授权只决定"问不问"，工作区围栏、备份链、`fs_undo`、
原子写、审计一个字都不动；本批也**不给工具新增任何能力**。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pet.chat import agent_progress as ap
from pet.chat import agent_tools as at
from pet.chat import agent_write as aw
from pet.chat import exec_trust as et
from pet.config import Config
from pet.scheduler import runtime as scheduler_runtime

WRITE_TOOL_NAMES = {"fs_write", "fs_edit", "fs_undo", "fs_move"}


# ---------------------------------------------------------------- 夹具与替身


def _workspace(tmp_path) -> Path:
    workspace = Path(tmp_path) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _seed(workspace: Path, name: str = "notes.txt", text: str = "原始内容\n") -> Path:
    target = workspace / name
    target.write_text(text, encoding="utf-8")
    return target


class _TierSpy:
    """档位提供者替身：记下被问了几次（= 授权判定真的走到 `WriteAuthorizer.tier`）。"""

    def __init__(self, tier: str) -> None:
        self.tier = str(tier)
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return self.tier


class _Confirmer:
    """确认面替身：记下每一次被问到的 `(tool, kind)`，按 `answer` 回答。"""

    def __init__(self, answer=True) -> None:
        self.answer = bool(answer)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, tool, kind, path="") -> bool:
        self.calls.append((str(tool), str(kind)))
        return self.answer


class _SchedulerConfig:
    """调度侧读到的配置面（形状与真货相同：`get` 直接绑定真实实现）。

    刻意不自己写一份 `get`：替身比真货"更好用"时，装配点里的判断会永远绿着
    （先例见 `tests/test_scheduler_runtime.py::_Config` 的注释）。
    """

    get = Config.get
    chat_settings = Config.chat_settings

    def __init__(self, config_dir, **values) -> None:
        self.dir = str(config_dir)
        self.instance_id = str(values.pop("instance_id", ""))
        self.data = dict(values)

    def set(self, key, value) -> None:
        self.data[str(key)] = value


def _chat_config(tmp_path, *, enabled: bool = True, trust_mode=None) -> Config:
    cfg = Config(base=tmp_path / "cfg")
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", bool(enabled))
    cfg.set("chat_agent_write_root", str(_workspace(tmp_path)))
    if trust_mode is not None:
        cfg.set("chat_agent_exec_trust_mode", trust_mode)
    return cfg


def _chat_registry(cfg):
    """聊天/助手派发侧的真实装配（`providers._tool_rounds` 走的就是这一条）。"""
    runtime = at.build_agent_runtime(cfg, "")
    assert runtime is not None
    cfg.agent = runtime
    registry = at.build_registry(cfg)
    assert registry is not None
    return registry


def _scheduler_config(tmp_path, *, enabled: bool = True, trust_mode=None):
    values = {
        "chat_agent_write_enabled": bool(enabled),
        "chat_agent_write_root": str(_workspace(tmp_path)),
    }
    if trust_mode is not None:
        values["chat_agent_exec_trust_mode"] = trust_mode
    return _SchedulerConfig(tmp_path / "sched-cfg", **values)


def _scheduler_registry(config):
    """定时任务的真实装配（`make_tool_runner` 到点用的就是这一条）。"""
    registry, _cacheable = scheduler_runtime._build_registry(config, "")  # noqa: SLF001
    assert registry is not None
    return registry


def _patch_authorization(monkeypatch, *, tier, confirmer=None, record_dir=""):
    """把**唯一那个接线 helper** 换成可观测替身（档位/确认面/记录面由用例决定）。

    这是"开档之后会怎样"的模拟：接线已经在了，档位换一下就该立刻改行为。用例只动这一处
    接线值——如果装配点根本没把值传下去，替身一次都不会被问到，用例因此红。
    """
    spy = _TierSpy(tier)
    auth = {"trust": spy, "confirmer": confirmer, "record_dir": record_dir}

    # 2026-10-31 改写：原文是 `lambda config: dict(auth)`。接线 helper 现在多了一个
    # 关键字参数（`confirmer=`，由 `build_registry` 从运行环境取），替身必须接受它，
    # 否则"接线在不在"这件事会被一个 TypeError 顶掉（那会把缺陷伪装成红/绿两可）。
    def _auth(config, **_kwargs):
        return dict(auth)

    monkeypatch.setattr(at, "write_authorization", _auth)
    return spy


def _denied_phases(items) -> list[str]:
    return [item.phase for item in items
            if isinstance(item, at.ToolProgress) and item.phase == ap.PHASE_DENIED]


# ---------------------------------------------------------------- 1. 两个装配点真的接线


def test_the_chat_assembly_point_consults_the_write_tier(tmp_path, monkeypatch):
    """聊天/助手派发侧：装配时传下去的档位提供者**在写的那一刻**被问到。"""
    workspace = _workspace(tmp_path)
    spy = _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_ALWAYS)
    registry = _chat_registry(_chat_config(tmp_path))

    outcome = registry.run("fs_write", {"path": "new.txt", "content": "正文\n"})

    assert outcome.ok is True, outcome.text
    assert spy.calls == 1, f"写授权没被接线（档位提供者被问了 {spy.calls} 次）"
    assert (workspace / "new.txt").read_text(encoding="utf-8") == "正文\n"


def test_the_scheduler_assembly_point_consults_the_write_tier(tmp_path, monkeypatch):
    """定时任务侧：同一条路，到点写文件的那一刻也要过授权判定。"""
    workspace = _workspace(tmp_path)
    spy = _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_ALWAYS)
    registry = _scheduler_registry(_scheduler_config(tmp_path))

    outcome = registry.run("fs_write", {"path": "plan.txt", "content": "到点了\n"})

    assert outcome.ok is True, outcome.text
    assert spy.calls == 1, f"调度侧写授权没接线（档位提供者被问了 {spy.calls} 次）"
    assert (workspace / "plan.txt").read_text(encoding="utf-8") == "到点了\n"


def test_both_assembly_points_read_one_and_the_same_authorization_helper(tmp_path, monkeypatch):
    """两处必须一致：取值来自同一个 helper，**不是**各拼一套（不一致就是两个真相）。

    2026-10-31 改写两处（开档批次：写授权有了落盘键与确认面）：
    - 原文 `def spy(config)` → `def spy(config, **kwargs)`：接线 helper 多了
      `confirmer=` 这一个关键字参数（`build_registry` 从运行环境取），只收 config 的替身
      会把"接线在不在"顶成一个 TypeError。
    - 原文 `assert auth["confirmer"] is None, "今天没有写确认面"` → 按**装配点**分别断言
      （见下）。理由：确认面从上一批的"根本没有"变成"由运行环境注入"——聊天侧注入了
      什么就必须原样传下去，调度侧永远没有（headless 没有窗）。新断言比原文更强：
      它不仅要求"没有"和"有"两种情形各自正确，还要求**同一个对象**被传下去。
    """
    seen: list[tuple[object, dict]] = []
    real = at.write_authorization

    def spy(config, **kwargs):
        auth = real(config, **kwargs)
        seen.append((config, auth))
        return auth

    monkeypatch.setattr(at, "write_authorization", spy)

    _chat_registry(_chat_config(tmp_path / "chat"))
    _scheduler_registry(_scheduler_config(tmp_path / "sched"))

    assert len(seen) == 2, f"两个装配点应该各问一次接线值：{len(seen)}"
    assert seen[0][1].keys() == seen[1][1].keys() == {"trust", "confirmer", "record_dir"}
    for _config, auth in seen:
        assert callable(auth["trust"]), "档位必须是每次写现读的可调用对象"
        assert auth["record_dir"] == "", "今天不落逐次记录（无消费者，见报告 §5）"
        assert auth["trust"]() == et.DEFAULT_WRITE_TRUST
    # 聊天/助手侧：运行环境没注入确认面时就是 None（需要确认的那一次 fail-closed），
    # 调度侧永远 None（没有确认窗）。
    assert seen[0][1]["confirmer"] is None, "测试装配没有注入确认面，必须原样传 None"
    assert seen[1][1]["confirmer"] is None, "调度器没有确认面：需要确认的那一次必须拒"
    assert not hasattr(scheduler_runtime, "write_authorization"), (
        "调度侧必须复用 `agent_tools` 那一份，不许自己再写一份")


def test_the_injected_write_confirmer_reaches_the_helper_unchanged(tmp_path, monkeypatch):
    """运行环境里的确认面必须**同一个对象**被交给接线 helper（多一层包装就多一处漂）。

    这是上一条的补角：原文只能证明"没有确认面"，证明不了"界面注入的那一个真的到了
    授权层"——而后者才是本批接线的目的。
    """
    seen: list[dict] = []
    real = at.write_authorization

    def spy(config, **kwargs):
        auth = real(config, **kwargs)
        seen.append(auth)
        return auth

    monkeypatch.setattr(at, "write_authorization", spy)

    answers: list[tuple[str, str]] = []

    def confirmer(tool, kind):
        answers.append((str(tool), str(kind)))
        return True

    cfg = _chat_config(tmp_path)
    runtime = at.build_agent_runtime(cfg, "", write_confirmer=confirmer)
    assert runtime is not None
    cfg.agent = runtime
    at.build_registry(cfg)

    assert seen, "装配点没有问接线值"
    assert seen[0]["confirmer"] is confirmer, "注入的确认面没有原样传到授权层"


# ---------------------------------------------------------------- 2. 默认行为逐调用不变


@pytest.mark.parametrize("trust_mode", [None, "confirm", "always", "garbage"])
def test_today_the_tier_is_the_default_one_and_never_the_middle_one(tmp_path, trust_mode):
    """**今天的默认**：档位恒为 `always`，拨不拨"免确认执行"都一样（本批的裁决）。

    把 `chat_agent_exec_trust_mode` 派生成写授权会在**已经存在的那一群用户**身上改行为
    （其中"免确认执行"那一群还会让定时任务里的覆盖写变成无面可问的 fail-closed 拒绝），
    所以本批只接线、不动档位。开档要新增落盘键并单独过 SETTINGS-CHANGE-GATES。
    """
    cfg = _chat_config(tmp_path, trust_mode=trust_mode)
    auth = at.write_authorization(cfg)

    assert auth["trust"]() == et.DEFAULT_WRITE_TRUST, trust_mode
    assert auth["trust"]() == et.WRITE_TRUST_ALWAYS, trust_mode
    assert auth["trust"]() != et.WRITE_TRUST_WORKSPACE, trust_mode


def test_the_tier_does_not_change_when_writes_are_disabled(tmp_path):
    """写开关关着时根本没挂写工具，档位取值同样不许跟着变（少一条分支少一个坑）。"""
    cfg = _chat_config(tmp_path, enabled=False)
    assert at.write_authorization(cfg)["trust"]() == et.DEFAULT_WRITE_TRUST
    assert WRITE_TOOL_NAMES.isdisjoint(set(_chat_registry(cfg).names))


@pytest.mark.parametrize("name,args", [
    ("fs_write", {"path": "brand-new.txt", "content": "新的\n"}),
    ("fs_write", {"path": "notes.txt", "content": "改过\n"}),
])
def test_the_default_chat_write_never_asks_and_matches_the_unwired_assembly(
        tmp_path, monkeypatch, name, args):
    """默认档位下**一次都不问**（有确认面也不问），结果与"没接线之前"逐字节一致。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    confirmer = _Confirmer(answer=False)
    _patch_authorization(monkeypatch, tier=et.DEFAULT_WRITE_TRUST, confirmer=confirmer)
    registry = _chat_registry(_chat_config(tmp_path))

    wired = registry.run(name, dict(args))

    assert wired.ok is True, wired.text
    assert confirmer.calls == [], f"默认档位下竟然问了用户：{confirmer.calls}"

    # 对照：没接线的装配（`write_tools` 的出厂口径）在同一份工作区上的结果
    plain_workspace = tmp_path / "plain"
    plain_workspace.mkdir()
    _seed(plain_workspace)
    plain = at.ToolRegistry(aw.write_tools(plain_workspace)).run(name, dict(args))

    assert (wired.ok, wired.code) == (plain.ok, plain.code), (wired.text, plain.text)
    target = str(args["path"])
    assert ((workspace / target).read_bytes()
            == (plain_workspace / target).read_bytes())


def test_the_default_chat_write_leaves_no_authorization_record(tmp_path):
    """默认路径**零新增写盘**：不出现 `write-trust.jsonl` / `exec-trust.jsonl`。"""
    cfg = _chat_config(tmp_path)
    cfg_dir = Path(cfg.dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)  # 目录先建好：真落了证据这里就看得见
    registry = _chat_registry(cfg)

    assert registry.run("fs_write", {"path": "a.txt", "content": "x\n"}).ok is True
    assert registry.run("fs_write", {"path": "a.txt", "content": "y\n"}).ok is True

    assert not (cfg_dir / et.WRITE_RECORD_FILENAME).exists(), "默认路径不该落写授权记录"
    assert not (cfg_dir / et.RECORD_FILENAME).exists(), "写文件不该碰执行侧的记录"


def test_the_default_scheduler_write_needs_no_confirmation(tmp_path):
    """定时任务默认路径同样逐调用不变（无确认面也不许被拒）。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    registry = _scheduler_registry(_scheduler_config(tmp_path))

    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "到点覆盖\n"})

    assert outcome.ok is True, outcome.text
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "到点覆盖\n"


# ---------------------------------------------------------------- 3. 无确认面 fail-closed


def test_the_chat_assembly_point_fails_closed_without_a_surface(tmp_path, monkeypatch):
    """`confirm` 档 + 没有确认面 → 一次都不许写，理由可读（不静默放行、不假装问过）。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_CONFIRM, confirmer=None)
    registry = _chat_registry(_chat_config(tmp_path))

    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "改\n"})

    assert outcome.ok is False
    assert outcome.code == "no_surface", outcome.code
    assert "没有执行" in outcome.text, outcome.text
    assert "确认" in outcome.text, outcome.text
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "原始内容\n"


def test_the_scheduler_assembly_point_fails_closed_without_a_surface(tmp_path, monkeypatch):
    """调度/headless 没有确认面：`workspace` 档下**新建放行、覆盖拒**，与新档位表一致。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_WORKSPACE, confirmer=None)
    config = _scheduler_config(tmp_path)
    registry = _scheduler_registry(config)

    created = registry.run("fs_write", {"path": "新文件.txt", "content": "新建\n"})
    assert created.ok is True, created.text
    assert (workspace / "新文件.txt").read_text(encoding="utf-8") == "新建\n"

    overwritten = registry.run("fs_write", {"path": "notes.txt", "content": "改\n"})
    assert overwritten.ok is False
    assert overwritten.code == "no_surface", overwritten.code
    assert "没有执行" in overwritten.text, overwritten.text
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "原始内容\n"


def test_an_answered_confirmation_lets_the_write_through(tmp_path, monkeypatch):
    """确认面被接线之后**真的会问**：回答 yes 就照常写（问的是工具与危险类）。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    confirmer = _Confirmer(answer=True)
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_CONFIRM, confirmer=confirmer)
    registry = _chat_registry(_chat_config(tmp_path))

    outcome = registry.run("fs_write", {"path": "notes.txt", "content": "改\n"})

    assert outcome.ok is True, outcome.text
    assert confirmer.calls == [("fs_write", et.WRITE_KIND_OVERWRITE)], confirmer.calls
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == "改\n"


def test_the_record_face_is_wired_and_lands_in_the_configured_directory(tmp_path, monkeypatch):
    """记录面也真的接下去了：配了目录就有证据，没配就一条都不写。"""
    workspace = _workspace(tmp_path)
    record_dir = tmp_path / "records"
    record_dir.mkdir()
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_WORKSPACE, record_dir=record_dir)
    registry = _chat_registry(_chat_config(tmp_path))

    outcome = registry.run("fs_write", {"path": "静默新建.txt", "content": "x\n"})

    assert outcome.ok is True, outcome.text
    path = et.write_record_path(record_dir)
    assert path.exists(), "接了记录面却没落证据"
    record = path.read_text(encoding="utf-8").splitlines()
    assert len(record) == 1 and '"auto_write"' in record[0], record
    assert (workspace / "静默新建.txt").exists()


# ---------------------------------------------------------------- 4. 不双重拒绝


def test_no_double_refusal_on_the_chat_assembly_point(tmp_path, monkeypatch):
    """外层放行、内层拒绝时**只有一句**：不出现"破坏性动作"那句，也不说两遍。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_CONFIRM, confirmer=None)
    registry = _chat_registry(_chat_config(tmp_path))

    items = list(registry.run_stream("fs_write", {"path": "notes.txt", "content": "改\n"}))
    final = items[-1]

    assert final.ok is False
    assert final.code == "no_surface"
    assert _denied_phases(items) == [ap.PHASE_DENIED]
    assert final.text.count("没有执行") == 1, f"同一句拒绝说了两遍：{final.text}"
    assert "是破坏性动作" not in final.text, f"外层不该在这条路上说话：{final.text}"


def test_no_double_refusal_on_the_scheduler_assembly_point(tmp_path, monkeypatch):
    """调度侧的注册表是另一个 `ToolRegistry` 实例，同样只许拒一次、只说一句。"""
    workspace = _workspace(tmp_path)
    _seed(workspace)
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_CONFIRM, confirmer=None)
    registry = _scheduler_registry(_scheduler_config(tmp_path))

    items = list(registry.run_stream("fs_write", {"path": "notes.txt", "content": "改\n"}))
    final = items[-1]

    assert final.ok is False
    assert final.code == "no_surface"
    assert _denied_phases(items) == [ap.PHASE_DENIED]
    assert final.text.count("没有执行") == 1, final.text


# ---------------------------------------------------------------- 5. fs_undo 一字不变


def test_fs_undo_is_never_asked_through_the_wired_assembly_point(tmp_path, monkeypatch):
    """`fs_undo` 是自己那次改动的回滚：任何档位都不问、不被拒（与本批之前逐字节一致）。"""
    workspace = _workspace(tmp_path)
    target = _seed(workspace)
    original = target.read_bytes()
    # 用既有原语造出一份"之前那次改动的备份"（这一步不经授权层，只是准备前置条件）。
    aw.fs_write({"path": "notes.txt", "content": "改\n"}, workspace)
    assert target.read_bytes() != original

    confirmer = _Confirmer(answer=False)
    _patch_authorization(monkeypatch, tier=et.WRITE_TRUST_CONFIRM, confirmer=confirmer)
    registry = _chat_registry(_chat_config(tmp_path))

    outcome = registry.run("fs_undo", {"path": "notes.txt"})

    assert confirmer.calls == [], f"fs_undo 竟然问了用户：{confirmer.calls}"
    assert outcome.ok is True, outcome.text
    assert target.read_bytes() == original


# ---------------------------------------------------------------- 6. 能力面没扩


def test_the_wiring_adds_no_tool_on_either_side(tmp_path):
    """本批只装授权粒度：两个装配点的写工具面逐字不变（四件，一个不多）。

    调度侧本来就只有 `write_tools` 那四件（目录/Office/PDF 那几族**只**挂在聊天侧的
    `agent_registry`），接线之后仍然如此——授权层不会顺手把能力面也带大。
    """
    chat_names = set(_chat_registry(_chat_config(tmp_path)).names)
    sched_names = set(_scheduler_registry(_scheduler_config(tmp_path)).names)

    assert WRITE_TOOL_NAMES <= chat_names
    assert WRITE_TOOL_NAMES <= sched_names
    # 只读族是白名单根带来的既有能力，不算本批新增；目录/Office/PDF 那几族一个都没有。
    assert not (sched_names & {"fs_mkdir", "fs_copy", "fs_delete", "fs_restore",
                               "fs_batch", "fs_office_edit", "fs_pdf_create"}), sched_names


def test_the_write_tier_key_is_now_a_real_persisted_authorization(tmp_path):
    """档位键从"只是个名字"变成**真正的持久授权键**（2026-10-31 开档批次改写）。

    原文（本批之前）::

        assert at.WRITE_TRUST_KEY not in cfg.data, "本批不许偷偷加配置键"
        assert not hasattr(cfg, at.WRITE_TRUST_KEY)
        cfg.set(at.WRITE_TRUST_KEY, "confirm")
        assert at.write_authorization(cfg)["trust"]() == et.DEFAULT_WRITE_TRUST

    原文钉的是"写档位没有落盘载体"这个**当时的现状**，理由是"新增授权键必须先过
    SETTINGS-CHANGE-GATES，本批不许偷偷加"。开档批次正是来做这件事的（键进了出厂默认
    表、reload 白名单、`_AUTHORIZATION_RULES`、设置页唯一的三态入口），所以原文的每一条
    都变成了**相反的真值**。新断言逐条对应，并补齐了原文表达不了的两件事（落盘才生效、
    缺键取默认），理由见 `docs/PR-REPORT-4.5-WRITE-TRUST-E2E-2026-10-31.md` §一。
    """
    cfg = _chat_config(tmp_path)

    assert at.WRITE_TRUST_KEY == "chat_agent_write_trust_mode"
    # ① 键真的在配置里（出厂默认 always = 引入写授权之前的行为）
    assert cfg.data[at.WRITE_TRUST_KEY] == "always"
    assert cfg.get(at.WRITE_TRUST_KEY) == "always"
    # ② 未保存的草稿**不构成授权**（`set` 只改内存；运行态读已落盘快照）
    cfg.set(at.WRITE_TRUST_KEY, "confirm")
    assert at.write_authorization(cfg)["trust"]() == "always", (
        "草稿被当成授权了：`set` 之后、`save` 之前运行态必须还是已落盘那一档")
    # ③ 真正落盘之后立刻生效（下一次写就按新档位判）
    assert cfg.save() is True
    assert at.write_authorization(cfg)["trust"]() == "confirm"
