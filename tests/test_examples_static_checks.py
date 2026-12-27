# -*- coding: utf-8 -*-
"""`examples/` 目录的静态守卫（PR #236 落地时新增）。

`examples/` 里的示例是给用户照抄的：一份配置片段、一个推送脚本、一段说明。它们
不在 `pet/` 里，所以既不会被产品测试覆盖，也不在 `ruff`/全量测试的注意力中心——
一旦产品侧的键名、事件词表或目录约定变了，示例会**静默过期**，用户照抄后得到的
现象是"配了但没反应"。本文件把示例与当前树之间的三条缝变成断言：

1. **配置键真存在**：旧版配置示例的每个键都必须被 `pet/config.py` 的 schema 认识。
   判据不用"抄一份键名清单"，而是把片段真的喂给 `_clean_agent_link_data()`——
   清洗器不认识/已退役的键会被丢掉，丢掉即红。
2. **相对链接真存在**：示例 markdown 里的每条相对链接都必须指向仓库里真实存在的
   文件（`PR #236` 原稿少一层 `../`，指向不存在的 `examples/docs/`）。
3. **示例 JSON 真能解析**：每个 `.json` 文件、markdown 里每个 `json` 代码块都要
   过 `json.loads`；`jsonc` 代码块允许整行 `//` 注释，注释剥掉后再解析。

另加两条示例专属的活性断言（不用静态文本猜）：

4. **路径可展开**：`custom_agents[].path` 不许留 `%VAR%`（桌宠只做 `expanduser()`），
   展开后必须是绝对路径，且落位符合读方的 `<config.dir>/agent-events/<key>.jsonl`。
5. **推送脚本与读方同一套词汇**：`--state` 的选项集必须等于
   `pet.agent_link.VALID_STATES`；脚本真跑一次写出的行必须被真 `CustomAgentMonitor`
   读成对应状态（脚本 → 文件 → 读方，端到端）。
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from pet.agent_link import VALID_STATES, CustomAgentMonitor
from pet.config import (
    Config,
    _AGENT_LINK_BUILTIN_KEYS,
    _clean_agent_link_data,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"

EXAMPLE_DIR = EXAMPLES / "marvis-custom-agent"
README = EXAMPLE_DIR / "README.md"
CONFIG = EXAMPLE_DIR / "agent_link.config.json"
SCRIPT = EXAMPLE_DIR / "push_marvis_event.py"

_LINK_RE = re.compile(r"\[[^\]]*\]\(([^()\s]+)\)")
_JSON_FENCE_RE = re.compile(r"```(json|jsonc)[ \t]*\n(.*?)```", re.DOTALL)
_SKIP_LINK_PREFIXES = ("http://", "https://", "mailto:", "#", "//")


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _json_files() -> list[Path]:
    return sorted(EXAMPLES.rglob("*.json")) if EXAMPLES.is_dir() else []


def _config_files() -> list[Path]:
    # PetCore 清单和资源由各自的加载器校验。通用 JSON、链接检查仍覆盖全目录。
    return [path for path in _json_files() if not path.is_relative_to(EXAMPLES / "petcore-mods")]


def _markdown_files() -> list[Path]:
    return sorted(EXAMPLES.rglob("*.md")) if EXAMPLES.is_dir() else []


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _custom_agent_entries() -> list[dict]:
    """示例里所有 `agent_link.custom_agents` 条目（清洗前原文）。"""
    entries: list[dict] = []
    for path in _config_files():
        payload = _load(path)
        block = payload.get("agent_link")
        if isinstance(block, dict):
            for item in block.get("custom_agents") or []:
                if isinstance(item, dict):
                    entries.append(item)
    return entries


def _strip_jsonc_comments(text: str) -> str:
    """去掉整行 `//` 注释（示例里不需要行尾注释，也就不用处理字符串内的 `//`）。"""
    return "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("//")
    )


# --------------------------------------------------------------- 存在性


def test_example_directory_is_complete():
    """示例目录的四个组成部分缺一不可——删文件不该是"测试变绿"的方式。"""
    assert EXAMPLE_DIR.is_dir(), f"示例目录不存在：{_rel(EXAMPLE_DIR)}"
    for path in (README, CONFIG, SCRIPT):
        assert path.is_file(), f"示例文件缺失：{_rel(path)}"


# --------------------------------------------------------------- 1. 配置键


@pytest.mark.parametrize("path", _json_files(), ids=_rel)
def test_example_json_file_parses(path: Path):
    """每个 .json 都是合法 JSON 对象（`json.loads` 能过）。"""
    payload = _load(path)
    assert isinstance(payload, dict), f"{_rel(path)} 顶层不是 JSON 对象"


def test_example_config_keys_exist_in_config_schema():
    """示例里的每个配置键都必须被 `pet/config.py` 认下来。

    判据是"清洗后还在、且值没被改写"，不是查一份手抄清单：`_clean_agent_link_data`
    会丢掉不认识的子键（历史上退役的键也走这条），所以键名写错、写到已退役的键上，
    或者照抄旧版本的键，都会在这里红。
    """
    schema = Config._initial_data()
    checked = 0
    for path in _config_files():
        payload = _load(path)
        unknown_sections = sorted(set(payload) - set(schema))
        assert not unknown_sections, (
            f"{_rel(path)} 用了 config.py schema 里没有的顶层段：{unknown_sections}"
        )
        block = payload.get("agent_link")
        if not isinstance(block, dict):
            continue
        checked += 1
        cleaned = _clean_agent_link_data(block)
        for key, value in block.items():
            assert key in cleaned, (
                f"{_rel(path)}: agent_link.{key} 不是当前 schema 认识的键"
                "（读入即被 _clean_agent_link_data 丢弃）"
            )
            if key != "custom_agents":
                assert cleaned[key] == value, (
                    f"{_rel(path)}: agent_link.{key} 被清洗器改写成 {cleaned[key]!r}"
                )
        raw_entries = [item for item in block.get("custom_agents") or [] if isinstance(item, dict)]
        assert len(cleaned["custom_agents"]) == len(raw_entries), (
            f"{_rel(path)}: custom_agents 有条目被清洗器丢弃（键名/路径不合法）"
        )
        for raw_entry, cleaned_entry in zip(raw_entries, cleaned["custom_agents"]):
            assert set(cleaned_entry) == {"key", "name", "path"}, (
                f"{_rel(path)}: custom_agents 条目字段集应为 key/name/path，"
                f"实际 {sorted(cleaned_entry)}"
            )
            for field, value in raw_entry.items():
                assert cleaned_entry[field] == value, (
                    f"{_rel(path)}: custom_agents.{field} 被清洗器改写"
                )
            assert cleaned_entry["key"] not in _AGENT_LINK_BUILTIN_KEYS, (
                f"{_rel(path)}: custom_agents.key 与内置键冲突"
                f"（{sorted(_AGENT_LINK_BUILTIN_KEYS)}）"
            )
            # 自定义通道的**开关键就是这个条目自己的 key**：`AgentLinkManager.apply_config`
            # 按 `agent_cfg.get(key, False)` 启停监视器，缺了这个键通道永远不启动。
            switch = cleaned_entry["key"]
            assert switch in cleaned, (
                f"{_rel(path)}: 缺 agent_link.{switch} 开关键——"
                "声明了 custom_agents 条目却没有开关，监视器不会启动"
            )
            assert isinstance(cleaned[switch], bool), (
                f"{_rel(path)}: agent_link.{switch} 应是布尔开关"
            )
    assert checked, "examples/ 下没有任何 agent_link 配置片段，本守卫形同虚设"


# --------------------------------------------------------------- 2. 相对链接


@pytest.mark.parametrize("path", _markdown_files(), ids=_rel)
def test_example_markdown_relative_links_resolve(path: Path):
    """示例 markdown 的每条相对链接都要落到仓库里真实存在的文件。"""
    text = path.read_text(encoding="utf-8")
    targets = [t for t in _LINK_RE.findall(text) if not t.startswith(_SKIP_LINK_PREFIXES)]
    for target in targets:
        bare = target.split("#", 1)[0]
        assert bare, f"{_rel(path)}: 链接 {target!r} 只有锚点"
        resolved = (path.parent / bare).resolve()
        assert resolved.exists(), (
            f"{_rel(path)}: 相对链接 {target!r} 解析到 {resolved}，该文件不存在"
        )
        assert ROOT in resolved.parents or resolved == ROOT, (
            f"{_rel(path)}: 相对链接 {target!r} 指向仓库外（{resolved}）"
        )


def test_readme_links_the_agent_link_protocol_from_the_right_depth():
    """示例在 `examples/<dir>/`，指向仓库根的 `docs/` 必须两层 `../../docs/`。"""
    targets = _LINK_RE.findall(README.read_text(encoding="utf-8"))
    protocol = [t for t in targets if t.endswith("docs/AGENT_LINK_PROTOCOL.md")]
    assert protocol, "README 没有指向 docs/AGENT_LINK_PROTOCOL.md"
    for target in protocol:
        assert target.startswith("../../docs/"), (
            f"README 的协议链接写成 {target!r}；示例在 examples/<dir>/ 里，"
            "指向仓库根 docs/ 要 ../../docs/...（少一层会解析到 examples/docs/）"
        )


# --------------------------------------------------------------- 3. JSON 代码块


@pytest.mark.parametrize("path", _markdown_files(), ids=_rel)
def test_example_markdown_json_blocks_parse(path: Path):
    """markdown 里的 `json` 代码块必须是完整可解析的 JSON（`jsonc` 允许整行注释）。"""
    blocks = _JSON_FENCE_RE.findall(path.read_text(encoding="utf-8"))
    for kind, body in blocks:
        text = body if kind == "json" else _strip_jsonc_comments(body)
        try:
            json.loads(text)
        except json.JSONDecodeError as exc:  # pragma: no cover - 失败路径才走到
            raise AssertionError(
                f"{_rel(path)} 的 ```{kind} 代码块不是可解析的 JSON：{exc}\n---\n{body}"
            ) from exc


def test_readme_has_a_parseable_json_example():
    """README 至少要有一段可解析的 JSON 示例——它是用户唯一会照抄的形态。"""
    blocks = _JSON_FENCE_RE.findall(README.read_text(encoding="utf-8"))
    assert blocks, "README 里没有任何 json 代码块"


# --------------------------------------------------------------- 4. 路径可展开


def test_example_custom_agent_paths_are_expandable():
    """`path` 只许用 `~`：桌宠只做 `expanduser()`，`%APPDATA%` 会被当成目录名。"""
    entries = _custom_agent_entries()
    assert entries, "examples/ 下没有 custom_agents 条目"
    for entry in entries:
        raw = entry["path"]
        assert "%" not in raw, (
            f"path 里出现了 %VAR% 占位符（{raw!r}）：桌宠对自定义 Agent 路径只做 "
            "`Path(path).expanduser()`，%APPDATA% 不会被展开，会被当成普通目录名"
        )
        expanded = Path(raw).expanduser()
        assert expanded.is_absolute(), f"path 展开后不是绝对路径：{expanded}"
        assert raw.startswith("~/"), f"path 应以 ~/ 开头才会被 expanduser 展开：{raw!r}"
        assert expanded.name == f"{entry['key']}.jsonl", (
            f"path 文件名应与条目 key 一致（{entry['key']}.jsonl），实际 {expanded.name}"
        )
        assert expanded.parent.name == "agent-events", (
            f"path 应落在读方的 agent-events 目录下，实际 {expanded.parent}"
        )


def test_readme_explains_how_percent_appdata_expands():
    """README 要把 `%APPDATA%` 怎么展开写清楚——这是 PR 原稿最容易被照抄错的地方。"""
    text = README.read_text(encoding="utf-8")
    assert "%APPDATA%" in text, "README 没有提到 %APPDATA%（用户是从这里知道它在哪的）"
    assert "echo %APPDATA%" in text, "README 没有给出 cmd 下的展开方式"
    assert "$env:APPDATA" in text, "README 没有给出 PowerShell 下的展开方式"
    assert "expanduser" in text, "README 没有点明读方只做 `~` 展开（expanduser）"
    assert "%VAR%" in text, "README 没有写明 `%VAR%` 这种写法在配置里不成立"


# --------------------------------------------------------------- 5. 推送脚本


def _run_script(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
    )


def test_push_script_state_choices_match_pet_vocabulary():
    """脚本 `--state` 的选项集必须等于读方的六态词汇表。"""
    done = _run_script("--help")
    assert done.returncode == 0, done.stderr
    match = re.search(r"--state \{([^}]*)\}", done.stdout)
    assert match, f"脚本 --help 里没有 --state 的选项列表：{done.stdout}"
    choices = {item.strip() for item in match.group(1).split(",") if item.strip()}
    assert choices == set(VALID_STATES), (
        f"脚本 --state 选项 {sorted(choices)} 与 VALID_STATES {sorted(VALID_STATES)} 不一致"
    )


def test_push_script_events_are_read_back_by_the_real_monitor(tmp_path: Path):
    """脚本 → 事件文件 → 真 `CustomAgentMonitor`：写出来的行必须被读成对应状态。

    直接调 `_poll()` 而不是 `start()`：本用例要验的是解析与归一这条缝，起轮询线程
    只会引入 1.5s 的等待，与判据无关。
    """
    events = tmp_path / "agent-events" / "marvis.jsonl"
    events.parent.mkdir(parents=True)
    events.write_text("", encoding="utf-8")

    monitor = CustomAgentMonitor("marvis", tmp_path, str(events))
    states: list[str] = []
    tools: list[str] = []
    monitor.state_changed.connect(lambda key, state: states.append(state))
    monitor.activity.connect(lambda key, tool: tools.append(tool))
    # 读方不回放历史：先空读一次建立基线偏移。
    monitor._poll(0)

    def push(*args: str) -> None:
        done = _run_script(*args, "--path", str(events))
        assert done.returncode == 0, done.stderr
        monitor._poll(0)

    push("--state", "working", "--tool", "bash")
    push("--event", "PreToolUse", "--tool", "bash")
    push("--state", "idle")

    assert states == ["working", "working", "idle"], states
    assert tools == ["bash", "bash"], tools
    for line in events.read_text(encoding="utf-8").splitlines():
        assert isinstance(json.loads(line), dict)


def test_push_script_writes_only_metadata(tmp_path: Path):
    """协议红线：只写 ts/agent/state/event/tool 这类元数据。"""
    events = tmp_path / "marvis.jsonl"
    done = _run_script("--state", "thinking", "--tool", "web_search", "--path", str(events))
    assert done.returncode == 0, done.stderr
    records = [json.loads(line) for line in events.read_text(encoding="utf-8").splitlines()]
    assert len(records) == 1, records
    assert set(records[0]) <= {"ts", "agent", "state", "event", "tool"}, records[0]
    assert records[0]["state"] == "thinking"
    assert records[0]["tool"] == "web_search"
    assert isinstance(records[0]["ts"], (int, float))


def test_push_script_refuses_empty_event(tmp_path: Path):
    """既没有 --state 也没有 --event 时必须非零退出，不写空事件。"""
    events = tmp_path / "marvis.jsonl"
    done = _run_script("--path", str(events))
    assert done.returncode != 0
    assert not events.exists()
