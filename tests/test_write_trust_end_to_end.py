# -*- coding: utf-8 -*-
"""写文件授权三档的**端到端**判据（2026-10-31，P7 第三批：开档）。

前两批交付了内核（`exec_trust.WRITE_TRUST_TABLE` / `write_decision`）与接线
（`write_tools` 拿到 `trust` / `confirmer` / `record_dir`），但档位**没有落盘载体**：
`write_authorization()` 恒返回 `DEFAULT_WRITE_TRUST`，用户在界面上没有任何选择。本批把
它做成真的可选能力，这个文件钉的是"真的可选、真的生效、真的全部覆盖"：

1. **出厂默认逐调用不变**：默认档 `always` 下**每一个**写工具都不问，结果与"完全没接
   授权层"的装配逐字节一致（升级安全网：默认用户不该感到任何变化）。
2. **三档真的生效**：`always` 不问 / `workspace` 新建不问、覆盖与移动问 / `confirm` 全问。
   判定真值表在 `tests/test_write_trust.py`，这里钉的是**经过真实装配后的行为**。
3. **拒绝与无面都 fail-closed**：用户点"不允许"、确认面抛错、确认面缺席（定时任务 /
   headless / 聊天窗）三种情形，一律**一个字节都不写**，理由可读（`denied_by_user` /
   `no_surface`），而且工作区（含 `.feiyu-backup`）逐文件哈希不变。
4. **全部写工具都过同一层**（最容易被将来新增工具打破的一条）：结构性判据是"五个写面
   工厂产出的每个非只读工具，要么在 `WRITE_TOOL_KINDS` 里、要么在 `WRITE_TOOL_EXEMPT`
   里有一句理由"；行为判据是"每个写工具都真的被问过一次，拒绝后零字节"。`fs_undo` 是
   唯一的豁免项（自己那次改动的回滚），并且它必须仍然能恢复原字节。
5. **已落盘才生效**：`set()` 之后、`save()` 之前的草稿不构成授权；落盘之后**下一次写**
   立刻按新档位判（不需要重启、不需要重建注册表）；`reload()` 之后仍然保持。
6. **脏值与读失败落最严、缺键落出厂默认**：两件不同的事，必须同时成立。
7. **生产链路的形状**：`build_registry` 在聊天链路上拿到的是 `ProviderConfig`（provider
   级形状，没有配置读口），真实配置在运行环境里——档位必须由运行环境的 provider 给。

原则同 `pet/chat/exec_trust.py`：这一层只决定"问不问"，工作区围栏、备份链、`fs_undo`、
原子写、审计一个字都没动。
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import file_corpus as fc  # noqa: E402 - 同目录的语料生成器（唯一真源）
from pet import config as config_mod
from pet.chat import agent_patch as apatch
from pet.chat import agent_tools as at
from pet.chat import agent_write as aw
from pet.chat import exec_trust as et
from pet.chat import fs_directory_ops as fdo
from pet.chat import ooxml_edit as ooxml
from pet.chat import pdf_document as pdfdoc
from pet.config import Config
from pet.scheduler import runtime as scheduler_runtime

#: 会真的写盘的**全部**工具（`agent_write.WRITE_TOOL_KINDS` 的键；新增写工具必须同时
#: 进这里，否则 `test_the_write_tool_table_and_this_test_agree` 会红）。
WRITE_TOOLS = (
    "fs_write",
    "fs_edit",
    "fs_move",
    "fs_patch",
    "fs_mkdir",
    "fs_copy",
    "fs_delete",
    "fs_restore",
    "fs_batch",
    "fs_office_edit",
    "fs_pdf_create",
)

#: 一个真实补丁（形状抄自 `tests/test_agent_patch.py`，那边已经钉过解析）。
NOTES_PATCH = """\
--- a/notes.txt
+++ b/notes.txt
@@ -1,2 +1,2 @@
 line one
-line two
+line TWO
"""

BASE_TEXT = "line one\nline two\nline three\n"


# ---------------------------------------------------------------- 夹具与替身


def _workspace(root) -> Path:
    workspace = Path(root) / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    return workspace


def _seed(workspace: Path) -> Path:
    notes = workspace / "notes.txt"
    notes.write_text(BASE_TEXT, encoding="utf-8")
    return notes


class _Tier:
    """档位提供者替身：记下被问了几次（= 授权判定真的走到 `WriteAuthorizer.tier`）。"""

    def __init__(self, tier: str) -> None:
        self.tier = str(tier)
        self.calls = 0

    def __call__(self) -> str:
        self.calls += 1
        return self.tier


class _Confirmer:
    """确认面替身：记下每一次 `(tool, kind)`，按 `answer` / `boom` 回答。"""

    def __init__(self, answer=True, *, boom: bool = False) -> None:
        self.answer = bool(answer)
        self.boom = bool(boom)
        self.calls: list[tuple[str, str]] = []

    def __call__(self, tool, kind, path="") -> bool:
        self.calls.append((str(tool), str(kind)))
        if self.boom:
            raise RuntimeError("确认面炸了（必须按没有确认面处理）")
        return self.answer


def _config(tmp_path, *, tier=None, workspace=None, tag: str = "cfg") -> Config:
    """真实 `Config`（档位**落盘**才有意义，所以这里真的 save 一次）。"""
    cfg = Config(base=Path(tmp_path) / tag)
    cfg.set("chat_agent_tools", True)
    cfg.set("chat_agent_write_enabled", True)
    cfg.set("chat_agent_write_root", str(workspace or _workspace(tmp_path)))
    if tier is not None:
        cfg.set("chat_agent_write_trust_mode", tier)
    assert cfg.save() is True
    return cfg


def _registry(config, *, confirmer=None, tier=None):
    """真实装配：`build_agent_runtime` → `build_registry`（聊天 / 助手走的就是这条）。

    ``tier`` 给了就把档位来源换成可观测替身（其余全部真实），用来证明"写的那一刻现读"。
    """
    spy = None
    runtime = at.build_agent_runtime(config, "", write_confirmer=confirmer)
    assert runtime is not None
    if tier is not None:
        spy = _Tier(tier)
        runtime = dataclasses.replace(runtime, write_trust_provider=spy)
    config.agent = runtime
    registry = at.build_registry(config)
    assert registry is not None
    return (registry, spy) if tier is not None else registry


def _xlsx(workspace: Path) -> Path:
    """一份真实 xlsx（用 `tests/file_corpus.py` 的唯一生成器，不手搭第二份 OOXML）。"""
    target = workspace / "book.xlsx"
    target.write_bytes(fc._zip(fc._xlsx_parts(  # noqa: SLF001 - 语料生成器的内部零件
        sheet_rows='<row r="1"><c r="A1" t="inlineStr"><is><t>hello</t></is></c></row>')))
    return target


def _prepare(tool: str, workspace: Path):
    """给一个写工具准备前置状态，返回 `(args, 期望的危险类)`。"""
    _seed(workspace)
    if tool == "fs_write":
        return {"path": "created.txt", "content": "新的\n"}, et.WRITE_KIND_CREATE
    if tool == "fs_edit":
        return ({"path": "notes.txt", "old_text": "line two", "new_text": "line TWO"},
                et.WRITE_KIND_OVERWRITE)
    if tool == "fs_move":
        return ({"source": "notes.txt", "target": "moved.txt"}, et.WRITE_KIND_MOVE)
    if tool == "fs_patch":
        return {"patch": NOTES_PATCH}, et.WRITE_KIND_OVERWRITE
    if tool == "fs_mkdir":
        return {"path": "made/deep"}, et.WRITE_KIND_CREATE
    if tool == "fs_copy":
        return ({"source": "notes.txt", "target": "copy.txt"}, et.WRITE_KIND_CREATE)
    if tool == "fs_delete":
        return {"path": "notes.txt"}, et.WRITE_KIND_MOVE
    if tool == "fs_restore":
        # 恢复的前置是"先删过"：用工具自己的删除路径建出真实的删除区与 journal。
        prepared = _plain_registry(workspace)
        deleted = prepared.run("fs_delete", {"path": "notes.txt"})
        assert deleted.ok is True, deleted.text
        return {"path": "notes.txt"}, et.WRITE_KIND_CREATE
    if tool == "fs_batch":
        return ({"operations": [{"operation_id": "op-1", "op": "mkdir", "path": "batch"}]},
                et.WRITE_KIND_CREATE)
    if tool == "fs_office_edit":
        _xlsx(workspace)
        return ({"path": "book.xlsx", "cell": "B2", "value": "9"},
                et.WRITE_KIND_OVERWRITE)
    if tool == "fs_pdf_create":
        return {"path": "out.pdf", "text": "hello"}, et.WRITE_KIND_CREATE
    raise AssertionError(f"没有给 {tool} 准备调用参数（新增写工具要同时补这里）")


def _plain_registry(workspace: Path):
    """与 `agent_registry` 同一份**工具面**，但一个授权面都不注入（对照组）。

    用它回答"接线到底改了结果没有"：同样的五个工厂、同样的工具名，唯一差别是
    `trust` / `confirmer` / `record_dir` 全为默认值（= 引入写授权之前的行为）。
    """
    tools = aw.write_tools(workspace, ())
    tools.extend(fdo.directory_tools(workspace, ()))
    tools.extend(ooxml.office_tools(workspace, ()))
    tools.extend(pdfdoc.document_tools(workspace))
    tools.extend(apatch.patch_tools(workspace, (workspace,)))
    return at.ToolRegistry(tools, destructive_confirmed=True)


#: 备份区目录名（`agent_write.BACKUP_DIR_NAME`）；统计它时只看**文件数**。
_BACKUP_DIR = ".feiyu-backup"


def _snapshot(root: Path, *, backups: bool = True) -> dict:
    """工作区逐文件快照（相对路径 → (大小, sha256)）；**含** `.feiyu-backup`。

    这才是"一个字节都没写"的判据：只看目标文件会漏掉备份区 / journal / 删除区里的痕迹。

    ``backups=False`` 时把备份区折成 ``.feiyu-backup/: 文件数``：备份区里的文件名带
    **工作区绝对路径的哈希**与时间戳、journal 正文里还写着源/目标的绝对路径，所以两个
    不同的工作区之间**连字节数都不可比**（实测差 1–2 字节就是路径长度差的）。可比且有意
    义的是"写没写、写了几份"（`test_the_default_tier_matches_the_unwired_assembly` 比的
    就是两个不同根，用的就是这个口径）。
    """
    files: dict = {}
    backup_count = 0
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if not backups and relative.startswith(_BACKUP_DIR + "/"):
            backup_count += 1
            continue
        payload = path.read_bytes()
        files[relative] = (len(payload), hashlib.sha256(payload).hexdigest())
    if not backups:
        files[f"{_BACKUP_DIR}/"] = backup_count
    return files


# ---------------------------------------------------------------- 1. 默认档逐调用不变


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_the_default_tier_still_never_asks_any_tool(tmp_path, tool):
    """出厂默认（`always`）：**每一个**写工具都照旧不问，而且真的写成功。

    升级安全网：默认用户不该因为"多了授权层"多看到一张卡，也不该少做成任何事。
    """
    workspace = _workspace(tmp_path)
    confirmer = _Confirmer(answer=False)
    registry = _registry(_config(tmp_path, workspace=workspace), confirmer=confirmer)
    args, _kind = _prepare(tool, workspace)

    outcome = registry.run(tool, args)

    assert outcome.ok is True, outcome.text
    assert confirmer.calls == [], f"默认档下竟然问了用户：{confirmer.calls}"


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_the_default_tier_matches_the_unwired_assembly(tmp_path, tool):
    """默认档的结果与"完全没接授权层"的装配逐文件一致（工作区快照相同）。"""
    wired_root = _workspace(Path(tmp_path) / "wired")
    plain_root = _workspace(Path(tmp_path) / "plain")
    args_wired, _kind = _prepare(tool, wired_root)
    args_plain, _kind2 = _prepare(tool, plain_root)

    wired = _registry(_config(Path(tmp_path) / "wired", workspace=wired_root))
    wired_outcome = wired.run(tool, args_wired)

    plain_outcome = _plain_registry(plain_root).run(tool, args_plain)

    assert (wired_outcome.ok, wired_outcome.code) == (plain_outcome.ok, plain_outcome.code)
    # 用户可见结果逐字节相同；备份区的文件名带"工作区绝对路径的哈希 + 时间戳"，
    # 两个不同根之间不可逐名比较，所以那里比数量与字节数（见 `_snapshot`）。
    assert _snapshot(wired_root, backups=False) == _snapshot(plain_root, backups=False)


# ---------------------------------------------------------------- 2. 三档真值（真实装配）


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_workspace_tier_only_lets_new_files_through_untouched(tmp_path, tool):
    """`workspace` 档：**新建**不问，覆盖 / 移动要问（三档里中间那一档真的存在）。"""
    workspace = _workspace(tmp_path)
    confirmer = _Confirmer(answer=True)
    registry, spy = _registry(
        _config(tmp_path, workspace=workspace), confirmer=confirmer, tier="workspace")
    args, kind = _prepare(tool, workspace)

    outcome = registry.run(tool, args)

    assert spy.calls == 1, "写的那一刻没有现读档位"
    if kind == et.WRITE_KIND_CREATE:
        assert confirmer.calls == [], f"新建竟然问了用户：{tool}"
    else:
        assert confirmer.calls == [(tool, kind)], f"{tool} 在 workspace 档下应该问一次"
    assert outcome.ok is True, outcome.text


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_confirm_tier_asks_every_tool_once_and_allows_when_answered(tmp_path, tool):
    """`confirm` 档：每一个写工具都问**一次**（不多问），同意之后照常写成功。"""
    workspace = _workspace(tmp_path)
    confirmer = _Confirmer(answer=True)
    registry = _registry(
        _config(tmp_path, tier="confirm", workspace=workspace), confirmer=confirmer)
    args, kind = _prepare(tool, workspace)

    outcome = registry.run(tool, args)

    assert outcome.ok is True, outcome.text
    assert confirmer.calls == [(tool, kind)], f"{tool} 应该恰好问一次：{confirmer.calls}"


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_always_tier_asks_nothing_even_with_a_surface(tmp_path, tool):
    """`always` 档：有确认面也不问（"完全免确认"必须是真的）。"""
    workspace = _workspace(tmp_path)
    confirmer = _Confirmer(answer=False)
    registry = _registry(
        _config(tmp_path, tier="always", workspace=workspace), confirmer=confirmer)
    args, _kind = _prepare(tool, workspace)

    outcome = registry.run(tool, args)

    assert outcome.ok is True, outcome.text
    assert confirmer.calls == []


# ---------------------------------------------------------------- 3. 拒绝 / 无面 / 抛错


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_refusal_writes_not_a_single_byte(tmp_path, tool):
    """用户点"不允许"：工具拒、原因可读、工作区（含备份区）逐文件哈希不变。"""
    workspace = _workspace(tmp_path)
    registry = _registry(
        _config(tmp_path, tier="confirm", workspace=workspace),
        confirmer=_Confirmer(answer=False))
    args, _kind = _prepare(tool, workspace)
    before = _snapshot(workspace)

    outcome = registry.run(tool, args)

    assert outcome.ok is False
    assert outcome.code == aw.WRITE_DENIED_CODE, outcome.text
    assert "拒绝" in outcome.text, outcome.text
    assert _snapshot(workspace) == before, f"{tool} 被拒之后磁盘变了"


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_missing_surface_fails_closed(tmp_path, tool):
    """没有确认面（定时任务 / headless / 聊天窗）：`no_surface` 拒，零字节。"""
    workspace = _workspace(tmp_path)
    registry = _registry(_config(tmp_path, tier="confirm", workspace=workspace))
    args, _kind = _prepare(tool, workspace)
    before = _snapshot(workspace)

    outcome = registry.run(tool, args)

    assert outcome.ok is False
    assert outcome.code == aw.WRITE_NO_SURFACE_CODE, outcome.text
    assert "没有可用的确认窗口" in outcome.text, outcome.text
    assert _snapshot(workspace) == before, f"{tool} 在没有确认面时竟然动了磁盘"


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_a_broken_surface_fails_closed(tmp_path, tool):
    """确认面抛错 = 没答上来：按没有确认面处理（不许静默放行）。"""
    workspace = _workspace(tmp_path)
    registry = _registry(
        _config(tmp_path, tier="confirm", workspace=workspace),
        confirmer=_Confirmer(boom=True))
    args, _kind = _prepare(tool, workspace)
    before = _snapshot(workspace)

    outcome = registry.run(tool, args)

    assert outcome.ok is False
    assert outcome.code == aw.WRITE_NO_SURFACE_CODE, outcome.text
    assert _snapshot(workspace) == before


class _SchedConfig:
    """调度侧读到的配置面（形状与真货相同：`get` 直接绑定真实实现）。

    刻意不自己写一份 `get`：替身比真货"更好用"时，装配点里的判断会永远绿着
    （先例见 `tests/test_scheduler_runtime.py::_Config` 的注释）。
    """

    get = Config.get
    chat_settings = Config.chat_settings

    def __init__(self, config_dir, **values) -> None:
        self.dir = str(config_dir)
        self.instance_id = ""
        self.data = dict(values)

    def persisted_get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value) -> None:
        self.data[str(key)] = value


def _scheduler_registry(tmp_path, **values):
    config = _SchedConfig(Path(tmp_path) / "sched-cfg", **values)
    registry, _cacheable = scheduler_runtime._build_registry(config, "")  # noqa: SLF001
    assert registry is not None
    return registry


def test_the_scheduler_refuses_writes_that_need_a_confirmation(tmp_path):
    """定时任务：`confirm` 档下写文件被拒（`no_surface`），文件不存在。

    产品裁决（写进设置页文案）：逐条确认档下定时任务没有确认窗，因此会拒绝写文件。
    这里钉的是"拒得可读、不崩、一个字节都不写"。
    """
    workspace = _workspace(tmp_path)
    registry = _scheduler_registry(
        tmp_path,
        chat_agent_write_enabled=True,
        chat_agent_write_root=str(workspace),
        chat_agent_write_trust_mode="confirm",
    )

    outcome = registry.run("fs_write", {"path": "plan.txt", "content": "到点了\n"})

    assert outcome.ok is False
    assert outcome.code == aw.WRITE_NO_SURFACE_CODE, outcome.text
    assert not (workspace / "plan.txt").exists()


def test_the_scheduler_still_writes_under_the_default_tier(tmp_path):
    """同一份定时任务装配在默认档（`always`）下照旧写成功（升级安全网的另一半）。"""
    workspace = _workspace(tmp_path)
    registry = _scheduler_registry(
        tmp_path,
        chat_agent_write_enabled=True,
        chat_agent_write_root=str(workspace),
    )

    outcome = registry.run("fs_write", {"path": "plan.txt", "content": "到点了\n"})

    assert outcome.ok is True, outcome.text
    assert (workspace / "plan.txt").read_text(encoding="utf-8") == "到点了\n"


# ---------------------------------------------------------------- 4. 全部写工具都过同一层


def test_every_write_tool_is_covered_by_the_same_layer(tmp_path):
    """结构性判据：五个写面工厂产出的非只读工具**必须**登记（或有豁免理由）。

    这一条防的是"以后新增一个写工具、忘了接线"：`authorize_write_tools` 只包
    `WRITE_TOOL_KINDS` 里有的名字，漏登记的写工具会**静默不过授权层**。判据从工厂的
    真实输出读，不读代码里的列表——工具一多出来这里就红。
    """
    workspace = _workspace(tmp_path)
    factories = (
        ("write_tools", lambda root: aw.write_tools(root, ())),
        ("patch_tools", apatch.patch_tools),
        ("directory_tools", fdo.directory_tools),
        ("office_tools", ooxml.office_tools),
        ("document_tools", pdfdoc.document_tools),
    )
    undeclared: list[str] = []
    for name, factory in factories:
        for spec in factory(workspace):
            if spec.read_only:
                continue
            if spec.name in aw.WRITE_TOOL_KINDS or spec.name in aw.WRITE_TOOL_EXEMPT:
                continue
            undeclared.append(f"{name}:{spec.name}")

    assert not undeclared, (
        "这些非只读工具既没有写面登记、也没有豁免理由（新增写工具请同时补 "
        f"`agent_write.WRITE_TOOL_KINDS`）：{undeclared}")


def test_the_write_tool_table_and_this_test_agree():
    """表与用例两侧的工具清单必须一致（只改一处就红）。"""
    assert set(aw.WRITE_TOOL_KINDS) == set(WRITE_TOOLS)
    assert set(aw.WRITE_TOOL_EXEMPT) == {"fs_undo"}


def test_fs_undo_is_exempt_and_still_restores_the_original_bytes(tmp_path):
    """`fs_undo` 不进授权层：最严档下也不问，而且**真的**把原字节恢复回来。

    它是"自己那次改动的回滚"，不是新的写意图：任何档位都不问、也不写记录。
    """
    workspace = _workspace(tmp_path)
    editor = _registry(
        _config(tmp_path, tier="confirm", workspace=workspace, tag="cfg-edit"),
        confirmer=_Confirmer(answer=True))
    _seed(workspace)
    edited = editor.run("fs_edit", {"path": "notes.txt", "old_text": "line two",
                                    "new_text": "line TWO"})
    assert edited.ok is True, edited.text
    assert (workspace / "notes.txt").read_text(encoding="utf-8") != BASE_TEXT

    strict_confirmer = _Confirmer(answer=False)
    strict = _registry(
        _config(tmp_path, tier="confirm", workspace=workspace, tag="cfg-undo"),
        confirmer=strict_confirmer)
    undone = strict.run("fs_undo", {"path": "notes.txt"})

    assert undone.ok is True, undone.text
    assert strict_confirmer.calls == [], "fs_undo 不该问用户（它是自己那次改动的回滚）"
    assert (workspace / "notes.txt").read_text(encoding="utf-8") == BASE_TEXT


# ---------------------------------------------------------------- 5. 已落盘才生效


def test_a_draft_tier_never_becomes_an_authorization(tmp_path):
    """`set()` 之后、`save()` 之前：运行态仍是已落盘那一档（草稿不是授权）。"""
    workspace = _workspace(tmp_path)
    cfg = _config(tmp_path, tier="confirm", workspace=workspace)
    confirmer = _Confirmer(answer=True)
    registry = _registry(cfg, confirmer=confirmer)

    cfg.set("chat_agent_write_trust_mode", "always")  # 只改内存，没落盘
    assert at.write_authorization(cfg)["trust"]() == "confirm", "未保存的草稿被当成了授权"

    outcome = registry.run("fs_write", {"path": "draft.txt", "content": "x\n"})

    assert confirmer.calls == [("fs_write", et.WRITE_KIND_CREATE)], (
        f"草稿态下应该仍然按 confirm 问一次：{confirmer.calls}")
    assert outcome.ok is True, outcome.text


def test_the_persisted_tier_takes_effect_on_the_next_write(tmp_path):
    """落盘成功 = 下一次写立刻按新档位判（不重启、不重建注册表）。"""
    workspace = _workspace(tmp_path)
    cfg = _config(tmp_path, tier="always", workspace=workspace)
    confirmer = _Confirmer(answer=True)
    registry = _registry(cfg, confirmer=confirmer)

    first = registry.run("fs_write", {"path": "a.txt", "content": "1\n"})
    assert first.ok is True and confirmer.calls == []

    cfg.set("chat_agent_write_trust_mode", "confirm")
    assert cfg.save() is True
    second = registry.run("fs_write", {"path": "b.txt", "content": "2\n"})

    assert second.ok is True, second.text
    assert confirmer.calls == [("fs_write", et.WRITE_KIND_CREATE)], "改档位没有立刻生效"


def test_the_tier_survives_a_reload(tmp_path):
    """`reload()` 之后仍是那一档（读的是落盘值，不是内存巧合）。"""
    _config(tmp_path, tier="workspace", workspace=_workspace(tmp_path))

    reloaded = Config(base=Path(tmp_path) / "cfg")
    assert reloaded.get("chat_agent_write_trust_mode") == "workspace"
    assert at.write_authorization(reloaded)["trust"]() == "workspace"


# ---------------------------------------------------------------- 6. 脏值 / 缺键 / cleaner


@pytest.mark.parametrize("dirty", [
    True, 1, "true", "on", "yes", ["always"], {"tier": "workspace"}, "", None, "always-ish",
])
def test_a_dirty_tier_on_disk_lands_on_the_strictest_one(tmp_path, dirty):
    """手改成任何"看起来像授权"的形态 → 一律 `confirm`（最严），绝不读成更宽的档。"""
    cfg = _config(tmp_path, workspace=_workspace(tmp_path))
    path = Path(cfg.path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["chat_agent_write_trust_mode"] = dirty
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    reloaded = Config(base=Path(tmp_path) / "cfg")
    assert reloaded.get("chat_agent_write_trust_mode") == "confirm", f"{dirty!r} 被当成授权"
    assert at.write_authorization(reloaded)["trust"]() == "confirm"


def test_a_missing_key_means_the_factory_default_not_the_strictest(tmp_path):
    """键不存在 = 用户从没选过 ⇒ 出厂默认 `always`（升级用户不该突然写不动）。

    这条与上一条是**两个不同的方向**，必须同时成立：脏值 / 读失败取最严，缺键取出厂默认。
    """
    cfg = _config(tmp_path, workspace=_workspace(tmp_path))
    path = Path(cfg.path)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("chat_agent_write_trust_mode", None)
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    reloaded = Config(base=Path(tmp_path) / "cfg")
    assert reloaded.get("chat_agent_write_trust_mode") == "always"
    assert at.write_authorization(reloaded)["trust"]() == "always"


def test_the_two_authorization_keys_never_share_a_cleaner():
    """四个授权键各用各的 cleaner 与缺省值（串用会让功能悄悄降级或悄悄放宽）。"""
    assert config_mod._AUTHORIZATION_KEYS == frozenset(
        {"chat_agent_exec_trust_mode", "chat_agent_write_trust_mode",
         "assistant_harness_approval", "assistant_harness_exec_tier"})
    assert config_mod._clean_authorization("chat_agent_write_trust_mode", "workspace") == (
        "workspace")
    assert config_mod._clean_authorization("chat_agent_exec_trust_mode", "workspace") == (
        "confirm")
    assert config_mod._default_authorization("chat_agent_exec_trust_mode") == "confirm"
    assert config_mod._default_authorization("chat_agent_write_trust_mode") == "always"
    # 配置层与授权层的档位闭集 / 兜底值 / 键名必须逐字相同（三处对账，见报告 §一）
    assert et.WRITE_TRUST_MODES == config_mod.WRITE_TRUST_MODES
    assert et.DEFAULT_WRITE_TRUST == config_mod.DEFAULT_WRITE_TRUST_MODE
    assert et.STRICTEST_WRITE_TRUST == config_mod.STRICTEST_WRITE_TRUST_MODE
    assert et.WRITE_TRUST_KEY == at.WRITE_TRUST_KEY


# ---------------------------------------------------------------- 7. 生产链路的形状


def test_the_provider_config_shape_still_reads_the_real_tier(tmp_path):
    """聊天链路里 `build_registry` 拿到的是 `ProviderConfig`：档位必须从运行环境读。

    这是本批实测踩到的一条真缺陷：`providers.stream()` 传进来的是 provider 级形状
    （一个 `chat_agent_*` 键都没有），档位若从它读就会"读崩 → 最严 → 所有写被拒"。
    现在档位由 `AgentRuntime.write_trust_provider` 给（它闭包住真实配置）。
    """
    from pet.chat.models import ProviderConfig, WebSearchSettings

    workspace = _workspace(tmp_path)
    cfg = _config(tmp_path, tier="confirm", workspace=workspace)
    confirmer = _Confirmer(answer=True)
    runtime = at.build_agent_runtime(cfg, "", write_confirmer=confirmer)

    provider_config = ProviderConfig("t", base_url="http://127.0.0.1:1", model="m")
    provider_config.web_search = WebSearchSettings(enabled=False)
    provider_config.agent = runtime
    assert not hasattr(provider_config, "get"), "用例前提：ProviderConfig 没有配置读口"

    registry = at.build_registry(provider_config)
    assert registry is not None
    outcome = registry.run("fs_write", {"path": "via-provider.txt", "content": "x\n"})

    assert outcome.ok is True, outcome.text
    assert confirmer.calls == [("fs_write", et.WRITE_KIND_CREATE)], (
        "档位没读到真实配置（表现是「要么不问、要么一律 no_surface」）")
    assert (workspace / "via-provider.txt").exists()


def test_a_runtime_without_a_tier_provider_keeps_the_factory_default(tmp_path):
    """没接线的装配（手工构造的运行环境）→ 出厂默认，不退化成"一律拒绝"。"""
    workspace = _workspace(tmp_path)
    runtime = at.AgentRuntime(write_root=workspace, fs_roots=(workspace,))
    assert runtime.write_trust_provider is None

    registry = at.ToolRegistry(
        aw.write_tools(workspace, (), trust=None), destructive_confirmed=True)
    outcome = registry.run("fs_write", {"path": "manual.txt", "content": "x\n"})

    assert outcome.ok is True, outcome.text
