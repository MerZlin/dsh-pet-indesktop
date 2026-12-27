# -*- coding: utf-8 -*-
"""斜杠命令内核层（解析器 + 命令注册表 + 候选数据）：只测内核，不测界面。

本批交付的是**可以脱离 Qt 单独跑的一层**：`pet/assistant/commands.py` 声明命令、
把输入框文本判成四态、给候选面板产出纯数据、并通过调用方注入的回调执行。界面接线
（输入框事件、`/` 弹面板、键盘上下选）是下一批，本文件**一个 QWidget 都不建**。

为什么这些用例值这么多条：这里判错的代价不是"体验差一点"，而是**直接吃掉用户输入**。

1. 输入框里就有大量合法正文以斜杠出现——`D:/proj/a/b`、`http://x/y`、`/a+/g` 正则、
   跨行粘贴的第二行 `/new`。只有**输入开头**的斜杠才有资格当命令；任何"文本里出现
   `/xxx` 就执行"的写法都会把路径和 URL 变成命令。
2. 认错命令与认不出命令要**不同处理**：认不出必须不执行、原文留着、能提示；绝不
   静默当成正文发出去，也绝不猜一个相近命令去执行。
3. 危险命令不许被"快捷入口"绕过确认：`/clear` 这类要在内核层就必须有确认文案，
   由界面负责问、由这里给话术。

本文件末尾三条守卫（零 Qt / 不碰面板 / 注册表不被解析改写）是给未来的人看的：
这一层一旦 import 了 Qt 或面板，"渲染数据能脱离 Qt 单测"这条就不成立了。
"""
from __future__ import annotations

import subprocess
import statistics
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
KERNEL = ROOT / "pet" / "assistant" / "commands.py"

#: 命令面声明的全部命令（顺序即候选面板的默认顺序）。
#: 2026-10-31（REWIND-WIRING）：`undo` 进场，十条变十一条——`/undo` 撤回**当前这一轮**
#: 改过的文件（内核 `pet/assistant/turn_rewind.py`）。
#: 2026-10-31（PLAN-UI）：`plan` 进场，十一条变十二条——`/plan` 进 / 出计划模式
#: （内核 `pet/assistant/plan_mode.py`，界面 `plan_card.py`）。它排在 `undo` 之后、
#: `help` 之前：`/help` 是所有清单的最后一行，新命令不许把它挤到中间。
#: 2026-10-31（SLASH-3）：`remember` 与 `workspace` 进场，十二条变十四条。两条都落在
#: `plan` 之后、`help` 之前（同一条规矩：`/help` 永远是最后一行）。候选面板的上限
#: `slash_palette.MAX_ROWS` 必须跟着长，否则最后两条会从"打个斜杠就看见"的清单里掉出去
#: （`tests/test_assistant_slash_ui.py::test_the_palette_cap_covers_every_declared_command`）。
#: 证据与"为什么只做这两条、拒了另外六条"：`.scratch/wave3/P9-COMMANDS-AND-AVAILABILITY.md` §1.2。
EXPECTED_NAMES = (
    "new", "clear", "history", "settings", "task",
    "attach", "stop", "retry", "model", "undo", "plan", "remember", "workspace",
    "effort", "mode", "resume", "fork", "rewind", "compact", "goal", "locale",
    "expert", "workflow", "btw", "help",
)


# --------------------------------------------------------------------------- 声明面


def test_the_declared_commands_are_exactly_these():
    """命令面逐条 declared：少一条就是功能缺失，多一条要同步这份清单。

    （2026-10-31 改写：原名 `test_the_ten_commands_are_declared`，断言内容从"十条"
    改成"这十一条"——不是放宽，`undo` 是新增的一条命令，清单必须跟着长；函数名
    里的"十条"已经与事实不符，所以一起改了。

    同日再改写一次（PLAN-UI）：清单加上 `plan`，十一条变十二条。同样不是放宽——
    断言仍是**逐条全等**（顺序在内），`/plan` 是 P1-2 新增的那一条。

    同日第三次改写（SLASH-3）：清单加上 `remember` 与 `workspace`，十二条变十四条。
    断言口径一个字没松：仍是逐条全等、顺序在内。
    """
    from pet.assistant.commands import BUILTIN_SPECS

    assert tuple(spec.name for spec in BUILTIN_SPECS) == EXPECTED_NAMES


def test_every_command_declares_chinese_copy():
    """每条命令都有一句人话：中文标题 + 一句话说明 + 中文别名。

    说明不是"给开发看的注释"——它要能直接贴在候选面板第二行，所以要求短
    （≤ :data:`SUMMARY_CHARS`），且不许出现 markdown 强调记号（QLabel 不渲染）。
    """
    from pet.assistant.commands import BUILTIN_SPECS

    for spec in BUILTIN_SPECS:
        assert spec.title.strip(), f"/{spec.name} 缺中文标题"
        assert spec.summary.strip(), f"/{spec.name} 缺一句话说明"
        assert len(spec.summary) <= 24, f"/{spec.name} 说明太长（{len(spec.summary)} 字）：{spec.summary}"
        assert "**" not in spec.summary and "`" not in spec.summary
        # 中文别名：至少有一条非 ASCII 的写法，用户不必记英文。
        assert any(not word.isascii() for word in (spec.title, *spec.aliases)), (
            f"/{spec.name} 没有中文别名，只能打英文")


def test_declared_copy_passes_the_settings_copy_lint():
    """文案与设置页同一把尺子（`tests/test_settings_copy_lint.py` 的判据）。

    复用那份 `_tokens` 而不是抄一份正则：判据只能有一处，抄第二份就等着漂移。
    实测口径：全大写缩写（≥2 字母）/ IPv4 字面量 / 黑名单词，一条都不许有。
    """
    from pet.assistant.commands import BUILTIN_SPECS
    from tests.test_settings_copy_lint import _tokens

    offenders = []
    for spec in BUILTIN_SPECS:
        for field in ("title", "summary", "argument_hint", "confirm"):
            text = getattr(spec, field)
            hits = _tokens(text)
            if hits:
                offenders.append(f"/{spec.name}.{field}: {sorted(hits)} | {text}")
        for alias in spec.aliases:
            hits = _tokens(alias)
            if hits:
                offenders.append(f"/{spec.name} 别名: {sorted(hits)} | {alias}")
    assert not offenders, "命令文案出现黑话：\n" + "\n".join(offenders)


def test_argument_mode_matches_the_hint():
    """参数档与提示文案必须自洽：不说要参数却给了提示，等于让界面自己猜。"""
    from pet.assistant.commands import ARG_NONE, BUILTIN_SPECS

    for spec in BUILTIN_SPECS:
        if spec.argument_mode == ARG_NONE:
            assert spec.argument_hint == "", f"/{spec.name} 不要参数却有提示：{spec.argument_hint}"
            assert spec.takes_argument is False
            assert spec.argument_required is False
        else:
            assert spec.argument_hint.strip(), f"/{spec.name} 可选参数缺提示文案"
            assert spec.takes_argument is True
            assert spec.argument_required is (spec.argument_mode == "required")


def test_every_danger_level_is_labelled_and_only_destructive_asks_to_confirm():
    """危险级别不许是死字段：三档都有中文标签，且只有「会丢内容」那档带确认问句。"""
    from pet.assistant.commands import (
        BUILTIN_SPECS, DANGER_DESTRUCTIVE, DANGER_LABELS, DANGERS,
    )

    assert set(DANGER_LABELS) == set(DANGERS)
    for level in DANGERS:
        assert DANGER_LABELS[level].strip(), f"危险级别 {level} 没有中文标签"
    for spec in BUILTIN_SPECS:
        assert spec.danger in DANGERS, f"/{spec.name} 的级别 {spec.danger} 未登记"
        if spec.danger == DANGER_DESTRUCTIVE:
            assert spec.confirm.strip(), f"/{spec.name} 会丢内容，却没有确认问句"
        else:
            assert spec.confirm == "", f"/{spec.name} 不危险却写了确认问句"
    # 清空当前对话是初版里唯一的破坏性动作，写死在用例里防止被悄悄降级。
    clear = next(spec for spec in BUILTIN_SPECS if spec.name == "clear")
    assert clear.danger == DANGER_DESTRUCTIVE


def test_duplicate_declarations_are_rejected_at_construction():
    """重名/重别名在构造期就炸，不留到运行期「谁先注册谁生效」。"""
    from pet.assistant.commands import CommandRegistry, CommandSpec

    first = CommandSpec(name="alpha", title="甲", summary="第一条")
    twin_name = CommandSpec(name="alpha", title="乙", summary="重名")
    twin_alias = CommandSpec(name="beta", title="甲", summary="别名撞了")
    for specs in ((first, twin_name), (first, twin_alias)):
        with pytest.raises(ValueError):
            CommandRegistry(specs)


def test_command_name_shape_is_validated():
    """命令名只能是 ASCII 小写词：`/NEW` 与 `/New` 靠折叠解析，声明里只留一种写法。"""
    from pet.assistant.commands import CommandRegistry, CommandSpec

    for bad in ("New", "ne w", "", "/new", "nEW"):
        with pytest.raises(ValueError):
            CommandRegistry((CommandSpec(name=bad, title="坏", summary="坏写法"),))


# --------------------------------------------------------------------------- 解析：非命令


@pytest.mark.parametrize("text", [
    "",
    "   ",
    "\n\n",
    "你好",
    # 路径：正文里的斜杠一个都不许被当命令。
    "帮我看看 D:/proj/a/b 这个文件",
    "C:/Users/me/Desktop",
    # URL。
    "http://example.com/x/y",
    "https://a.com/b?c=/d",
    # 正则。
    "正则 /a+/g 能用吗",
    "s/old/new/g",
    # 斜杠不在开头（前面有字，哪怕只隔空格）。
    "see /new",
    "   hi /new",
    # 多行粘贴：第二行以 /new 开头，整段仍是正文。
    "第 1 行\n/new 在第二行",
    # 中文全角斜杠出现在中间。
    "中文／斜杠不是命令",
    # 引号包起来的命令字样同样是正文。
    "「/help」这个怎么写",
])
def test_plain_text_is_never_eaten(text):
    """不是命令的输入必须原样保留，且 kind 明确是 plain（界面据此直接发送）。"""
    from pet.assistant.commands import KIND_PLAIN, parse_input

    parsed = parse_input(text)
    assert parsed.kind == KIND_PLAIN, f"{text!r} 被误判成 {parsed.kind}"
    assert parsed.is_command is False
    assert parsed.text == text, "原文必须逐字保留（调用方要回填输入框）"
    assert parsed.name == ""
    assert parsed.spec is None


def test_empty_input_is_plain_not_bare():
    """空输入不是「只打了斜杠」：两种状态对界面是两件事（一个什么都不做、一个弹候选）。"""
    from pet.assistant.commands import KIND_PLAIN, parse_input

    for text in ("", "   ", "\n\t "):
        assert parse_input(text).kind == KIND_PLAIN


# --------------------------------------------------------------------------- 解析：命令


@pytest.mark.parametrize("text,expected", [
    ("/new", "new"),
    # 前后空格（含换行、全角空格）都不影响识别。
    ("  /new  ", "new"),
    ("/new\n", "new"),
    ("　/new", "new"),
    # 大小写折叠。
    ("/NEW", "new"),
    ("/New", "new"),
    # 中文全角斜杠。
    ("／new", "new"),
    ("／ new", "new"),
    # 中文别名与中文标题。
    ("/新对话", "new"),
    ("/新", "new"),
    ("/清空对话", "clear"),
    ("/MODEL", "model"),
])
def test_leading_slash_commands_are_recognised(text, expected):
    """解析的容错范围：前后空白 / 大小写 / 全角斜杠 / 中文别名。"""
    from pet.assistant.commands import KIND_COMMAND, parse_input

    parsed = parse_input(text)
    assert parsed.kind == KIND_COMMAND, f"{text!r} 没被认成命令"
    assert parsed.name == expected
    assert parsed.is_command is True
    assert parsed.is_known is True
    assert parsed.spec is not None and parsed.spec.name == expected
    assert parsed.text == text, "命令的原文也要逐字保留"


def test_command_argument_is_split_off():
    """带参数的切分：参数串保留原样，切好的词表另给（不猜、不改写）。"""
    from pet.assistant.commands import KIND_COMMAND, parse_input

    parsed = parse_input("/model gpt-5-mini")
    assert parsed.kind == KIND_COMMAND
    assert parsed.name == "model"
    assert parsed.argument == "gpt-5-mini"
    assert parsed.arguments == ("gpt-5-mini",)
    assert parsed.text == "/model gpt-5-mini"

    bare = parse_input("/new")
    assert bare.argument == ""
    assert bare.arguments == ()


def test_argument_can_be_separated_by_full_width_space():
    """中文输入法下打出来的全角空格也是分隔符（用户的键就是那么打出来的）。"""
    from pet.assistant.commands import parse_input

    parsed = parse_input("/model　gpt-5")
    assert parsed.name == "model"
    assert parsed.argument == "gpt-5"


def test_only_a_slash_is_bare():
    """只有斜杠（可带空白）时是 bare：不要执行、也不当成正文，界面弹候选。"""
    from pet.assistant.commands import KIND_BARE, parse_input

    for text in ("/", "／", "/   ", "  /  ", "/\n", "/　"):
        parsed = parse_input(text)
        assert parsed.kind == KIND_BARE, f"{text!r} 被判成 {parsed.kind}"
        assert parsed.is_command is True
        assert parsed.name == ""
        assert parsed.spec is None
        assert parsed.text == text


# --------------------------------------------------------------------------- 解析：未知命令


def test_unknown_command_is_not_executed_and_text_is_kept():
    """未知命令：不执行、不算正文、原文留着（用户改一个字就能重试）。"""
    from pet.assistant.commands import KIND_UNKNOWN, parse_input

    for text in ("/nw", "/zzz", "//new", "/notacommand 带参数"):
        parsed = parse_input(text)
        assert parsed.kind == KIND_UNKNOWN, f"{text!r} 被判成 {parsed.kind}"
        assert parsed.is_command is True
        assert parsed.is_known is False
        assert parsed.spec is None
        assert parsed.name == ""
        assert parsed.text == text, "未知命令的原文必须原样留着"
    # 未识别的命令不做参数切分（连"它有几个参数"都不该假装知道）。
    assert parse_input("/zzz a b").argument == ""
    assert parse_input("/zzz a b").arguments == ()


def test_unknown_command_keeps_the_typed_word_for_the_hint():
    """提示要能回显用户打的词：`没有这个命令：/nw`，而不是回显规范名。"""
    from pet.assistant.commands import parse_input

    assert parse_input("/nw").typed == "nw"
    assert parse_input("/nw").label == "/nw"
    # 大小写与全角斜杠都要按用户打的那一份回显。
    assert parse_input("/NW").typed == "NW"
    assert parse_input("／NW").label == "/NW"


def test_original_text_is_preserved_for_every_state():
    """四态通吃的一条铁律：`text` 永远是逐字原文（界面靠它回填、靠它判脏）。"""
    from pet.assistant.commands import parse_input

    samples = [
        "", "   ", "你好 /new", "  /new  ", "/new", "/", "／", "/nw",
        "/attach \"C:/a b/c.txt\"", "/model　gpt", "D:/a/b",
    ]
    for text in samples:
        assert parse_input(text).text == text, f"{text!r} 的原文被改写了"


# --------------------------------------------------------------------------- 参数切分


def test_arguments_split_on_quotes():
    """引号把空格收进一个词：路径带空格时用户只能靠引号，切错就是"文件不存在"。"""
    from pet.assistant.commands import split_arguments

    assert split_arguments("") == ()
    assert split_arguments("   ") == ()
    assert split_arguments("a b") == ("a", "b")
    assert split_arguments('"C:/a b/c.txt"') == ("C:/a b/c.txt",)
    assert split_arguments("'C:/a b/c.txt' d") == ("C:/a b/c.txt", "d")
    assert split_arguments("a\tb\nc") == ("a", "b", "c")
    # 未闭合的引号：余下全部当一个词（fail-soft，不丢字符也不报错）。
    assert split_arguments('"C:/a b') == ("C:/a b",)
    # 空引号保留成空词（不偷偷吞掉，调用方自己判空并说人话）。
    assert split_arguments('""') == ("",)


def test_quotes_are_literal_delimiters_not_escapes():
    """反斜杠**不是**转义符：Windows 路径里的 `\\n` 必须原样留着。

    做转义会把 `C:\\new` 变成换行——这是比"切错词"更糟的静默改写。
    """
    from pet.assistant.commands import split_arguments

    assert split_arguments(r"C:\new\a.txt") == (r"C:\new\a.txt",)
    assert split_arguments(r'"C:\new folder\a.txt"') == (r"C:\new folder\a.txt",)
    # 引号只在词首生效：中段出现的引号是普通字符。
    assert split_arguments('a"b c"') == ('a"b', 'c"')
    # 引号结束后紧跟非空白仍在同一个词里。
    assert split_arguments('"a b"c') == ("a bc",)


# --------------------------------------------------------------------------- 候选过滤


def test_empty_query_lists_every_command_in_declaration_order():
    """空查询 = 全部命令，按声明顺序（面板刚打开时看到的第一屏是稳定的）。"""
    from pet.assistant.commands import suggest

    candidates = suggest("")
    assert tuple(c.spec.name for c in candidates) == EXPECTED_NAMES
    assert all(c.score == 0 and c.spans == () for c in candidates)


def test_prefix_ranks_above_substring_and_subsequence():
    """排序口径：前缀 > 子串 > 子序列，同档按声明顺序（可预测，不靠排序偶然）。

    （2026-10-31 PLAN-UI 改写：原文断言 `["attach", "clear", "task"]`。`/plan` 进场后
    `suggest("a")` 多命中一条——`a` 在 `plan` 里是**子串**，与 `clear`/`task` 同档，同档
    按声明顺序垫在最后。这不是放宽：清单仍是逐条全等，而且下面新加的一条把"哪一条在
    前缀档、哪三条在同档、同档靠声明顺序"这三件事都钉住了。）

    同日再改写一次（SLASH-3）：`/workspace` 进场后 `a` 在 `workspace`（work-sp**a**ce）
    里也是子串，同档按声明顺序排在 `plan` 之后。同样不是放宽——清单仍逐条全等，
    并且新加的两条断言把"新命令落在子串档、与 clear/task/plan 同分"钉住。
    """
    from pet.assistant.commands import suggest

    names = [c.spec.name for c in suggest("a")]
    assert names == [
        "attach", "clear", "task", "plan", "workspace", "compact", "goal", "locale",
        "effort",
    ], names
    # attach 是**前缀**档；compact/goal/locale 是命令名子串档；effort 只有别名
    # variant 命中子串（别名档低于命令名档，所以排在最后）。
    scores = {c.spec.name: c.score for c in suggest("a")}
    assert scores["attach"] > scores["clear"], scores
    same = [scores[name] for name in (
        "clear", "task", "plan", "workspace", "compact", "goal", "locale")]
    assert len(set(same)) == 1, scores
    assert scores["effort"] < scores["compact"], scores

    # 新进场的两条都不许挤进 `/n` 的头部：`/new` 仍是第一名（它是名字前缀档，
    # 其余命中 `n` 的都只是子串/子序列档）。
    assert [c.spec.name for c in suggest("n")][0] == "new", (
        [c.spec.name for c in suggest("n")])

    # "is" 在 history 里是子串（hist-OR-y 之外还夹着 is）；settings 里 i…s 只是跳字母
    # 的子序列（i 在第 5 位、s 在第 8 位）。两者都该命中，但子串必须排前面。
    ranked = [c.spec.name for c in suggest("is")]
    assert ranked == ["history", "settings"], ranked
    assert suggest("is")[0].score > suggest("is")[1].score

    assert [c.spec.name for c in suggest("cl")] == ["clear", "locale"]


def test_alias_and_title_are_searchable():
    """中文别名要能搜：用户记不住 `/clear`，但会打「清空」。"""
    from pet.assistant.commands import suggest

    clear = suggest("清")
    assert clear and clear[0].spec.name == "clear"
    assert clear[0].alias == "清空对话"
    assert clear[0].alias_spans == ((0, 1),)

    new = suggest("新")
    assert new and new[0].spec.name == "new"
    # 单字「新」与该条声明的别名「新」全等 → 别名档全等（90）压过标题档前缀（70），
    # 所以回显的命中词是"新"而不是"新对话"——全等永远优先，这条规则对用户是直觉的。
    assert new[0].alias == "新"
    # 标题同样能搜：打标题的前两个字就够（不是只有别名可搜）。
    assert suggest("新对")[0].alias == "新对话"


def test_exact_name_scores_highest_and_spans_cover_the_typed_part():
    """高亮数据：label 里命中的那一段（含 `+1` 偏移，因为 label 带前导斜杠）。"""
    from pet.assistant.commands import suggest

    candidates = suggest("model")
    assert [c.spec.name for c in candidates] == ["model"]
    top = candidates[0]
    assert top.score == 100
    assert top.label == "/model"
    assert top.spans == ((1, 6),), "命中段要按 label 的坐标给，界面直接涂"
    assert top.alias == "" and top.alias_spans == ()

    prefix = suggest("mo")[0]
    assert prefix.spec.name == "model"
    assert prefix.spans == ((1, 3),)


def test_case_folding_applies_to_search_too():
    """搜「MODEL」与搜「model」是同一件事（用户开着大写锁打字）。"""
    from pet.assistant.commands import suggest

    upper = suggest("MODEL")
    lower = suggest("model")
    assert [c.spec.name for c in upper] == [c.spec.name for c in lower] == ["model"]
    assert upper[0].spans == ((1, 6),)


def test_subsequence_match_reports_merged_spans():
    """子序列（跳字母）也能命中，但排在后面；高亮段按连续区间合并。"""
    from pet.assistant.commands import suggest

    candidates = suggest("hst")
    assert candidates, "hst 应该能模糊命中 history"
    top = candidates[0]
    assert top.spec.name == "history"
    assert top.score < 60, "子序列是最后一档，不许压过前缀/子串"
    # "history" 里 h(0) s(2) t(3) → label "/history" 里 1, 3..4
    assert top.spans == ((1, 2), (3, 5)), top.spans


def test_query_with_the_leading_slash_is_accepted():
    """界面可能直接把输入框整段递进来，所以带斜杠的查询也要能吃。"""
    from pet.assistant.commands import suggest

    assert [c.spec.name for c in suggest("/mo")] == [c.spec.name for c in suggest("mo")]


def test_no_match_returns_nothing():
    """搜不到就是空列表——不许"最相近的一个"这种会误导的兜底。"""
    from pet.assistant.commands import suggest

    assert suggest("zzzq") == ()


def test_candidate_limit_is_respected():
    """面板最多显示几条由界面定：limit 一定要真的截断。"""
    from pet.assistant.commands import suggest

    assert len(suggest("", limit=3)) == 3
    assert len(suggest("", limit=None)) == len(EXPECTED_NAMES)
    assert len(suggest("a", limit=1)) == 1


# --------------------------------------------------------------------------- 执行（回调由调用方注入）


def _recording_registry():
    """一个只做记录、不碰面板的假调用方（本层不需要任何 UI 就能验完执行路径）。"""
    from pet.assistant.commands import CommandRegistry

    calls = []

    def record(call):
        calls.append(call)
        return f"ran:{call.spec.name}:{call.argument}"

    registry = CommandRegistry()
    for spec in registry.commands():
        registry.bind(spec.name, record)
    return registry, calls


def test_invoke_runs_the_injected_callback_with_the_arguments():
    """执行路径：回调拿到 spec + 原文 + 参数，返回值原样带回。"""
    from pet.assistant.commands import STATUS_EXECUTED

    registry, calls = _recording_registry()
    outcome = registry.invoke(registry.parse("/model gpt-5"))

    assert outcome.status == STATUS_EXECUTED
    assert outcome.name == "model"
    assert outcome.argument == "gpt-5"
    assert outcome.value == "ran:model:gpt-5"
    assert len(calls) == 1
    assert calls[0].spec.name == "model"
    assert calls[0].arguments == ("gpt-5",)
    assert calls[0].text == "/model gpt-5"


def test_invoke_does_nothing_for_plain_and_bare_input():
    """非命令与"只打了斜杠"都不执行（界面：一个直接发送、一个弹候选）。"""
    from pet.assistant.commands import STATUS_INCOMPLETE, STATUS_SKIPPED

    registry, calls = _recording_registry()
    assert registry.invoke(registry.parse("你好 /new")).status == STATUS_SKIPPED
    assert registry.invoke(registry.parse("/")).status == STATUS_INCOMPLETE
    assert calls == [], "非命令输入绝不许触发任何命令回调"


def test_invoke_refuses_unknown_command_and_suggests_one():
    """未知命令：不执行、给一句人话、能指出最像的那条。"""
    from pet.assistant.commands import STATUS_UNKNOWN

    registry, calls = _recording_registry()
    outcome = registry.invoke(registry.parse("/nw"))

    assert outcome.status == STATUS_UNKNOWN
    assert calls == []
    assert "/nw" in outcome.message
    assert "/new" in outcome.message, outcome.message


def test_unknown_command_without_a_close_match_still_says_something():
    """没有相近命令时只回显原文，不硬推一个。"""
    from pet.assistant.commands import STATUS_UNKNOWN

    registry, _ = _recording_registry()
    outcome = registry.invoke(registry.parse("/zzzq"))
    assert outcome.status == STATUS_UNKNOWN
    assert "/zzzq" in outcome.message
    assert "/" not in outcome.message.replace("/zzzq", ""), outcome.message


def test_unbound_command_is_reported_not_silently_dropped():
    """本层不 import 面板：没接上执行入口时如实说"还不能用"，不许装作执行成功。"""
    from pet.assistant.commands import STATUS_UNBOUND, CommandRegistry

    registry = CommandRegistry()
    assert set(registry.unbound()) == set(EXPECTED_NAMES)
    outcome = registry.invoke(registry.parse("/new"))
    assert outcome.status == STATUS_UNBOUND
    assert "/new" in outcome.message
    assert outcome.value is None


def test_destructive_command_needs_an_explicit_confirm():
    """会丢内容的命令：默认只回一句确认问句，回调**一次都不许跑**。"""
    from pet.assistant.commands import STATUS_EXECUTED, STATUS_NEEDS_CONFIRM

    registry, calls = _recording_registry()

    blocked = registry.invoke(registry.parse("/clear"))
    assert blocked.status == STATUS_NEEDS_CONFIRM
    assert blocked.message, "确认态必须带一句问用户的话"
    assert calls == []

    confirmed = registry.invoke(registry.parse("/clear"), confirm_destructive=True)
    assert confirmed.status == STATUS_EXECUTED
    assert len(calls) == 1


def test_a_handler_that_raises_is_reported_not_propagated():
    """命令回调炸了不许把异常甩到界面上（那会打断输入），要变成一句可见的失败。"""
    from pet.assistant.commands import STATUS_FAILED, CommandRegistry

    def boom(call):
        raise RuntimeError("磁盘满了")

    registry = CommandRegistry()
    registry.bind("new", boom)
    outcome = registry.invoke(registry.parse("/new"))

    assert outcome.status == STATUS_FAILED
    assert "磁盘满了" in outcome.message
    assert outcome.value is None


def test_rebinding_replaces_the_previous_callback():
    """重新接线是允许的（界面重建时会再 bind 一次），以最后一次为准。"""
    from pet.assistant.commands import CommandRegistry

    registry = CommandRegistry()
    registry.bind("new", lambda call: "old").bind("new", lambda call: "new")
    assert registry.invoke(registry.parse("/new")).value == "new"
    assert registry.handler("new") is not None
    assert "new" not in registry.unbound()


def test_binding_an_unknown_name_is_rejected():
    """接错名字要当场炸：静默忽略等于命令永远点不动却没人知道。"""
    from pet.assistant.commands import CommandRegistry

    registry = CommandRegistry()
    with pytest.raises(KeyError):
        registry.bind("nosuch", lambda call: None)
    # 绑定时不带斜杠是唯一写法（`/new` 是界面上显示的名字，不是键）。
    with pytest.raises(KeyError):
        registry.bind("/new", lambda call: None)


def test_parsing_and_suggesting_do_not_mutate_the_registry():
    """解析/过滤都是只读的：同一个输入跑两次结果逐字段相同。"""
    from pet.assistant.commands import CommandRegistry

    registry = CommandRegistry()
    before = tuple((s.name, s.title) for s in registry.commands())
    first = registry.parse("/model gpt")
    second = registry.parse("/model gpt")
    suggest_first = tuple((c.spec.name, c.score) for c in registry.suggest("mo"))
    suggest_second = tuple((c.spec.name, c.score) for c in registry.suggest("mo"))

    assert (first.kind, first.name, first.argument) == (second.kind, second.name, second.argument)
    assert suggest_first == suggest_second
    assert tuple((s.name, s.title) for s in registry.commands()) == before
    assert registry.unbound() == tuple(s.name for s in registry.commands())


def test_custom_registry_declares_the_unknown_boundary():
    """命令集是可扩展的：只声明一条时，其它命令就是"不认识"（不硬编码在界面里）。"""
    from pet.assistant.commands import KIND_UNKNOWN, CommandRegistry, CommandSpec

    registry = CommandRegistry((CommandSpec(name="echo", title="回显", summary="把参数念一遍",
                                            argument_mode="required", argument_hint="一句话"),))
    assert registry.parse("/echo hi").name == "echo"
    assert registry.parse("/new").kind == KIND_UNKNOWN
    assert [c.spec.name for c in registry.suggest("")] == ["echo"]


# --------------------------------------------------------------------------- 声明式可用性


def test_availability_defaults_to_always_and_only_new_has_a_real_hook():
    """`available(state)` 是**声明**的一部分：默认「什么时候都能用」，今天只有一条真判据。

    **边界（照取证 §3.1 写死）**：`available` 判的是"从面板实时状态就能算出来的事"（忙不忙），
    它**不取代** `_confirm_prechecks`——那一层判的是"这事现在办得成吗"（要读盘、要花钱），
    只能在用户真要动手时跑。一句话：**`available` = 灰不灰；`precheck` = 办不办得成。**
    两个都留着。

    **为什么只有 `/new` 挂钩子**：`/stop` 空闲时的回执（「这一轮没在跑，没有可停的」）与
    `/retry` 的那两句都是**执行结论**，不是"这条命令现在不能用"——把它们画成灰的会让用户
    以为命令不存在，比现状更差。所以那两条的判据留在回调里（行为一个字节没变）。
    """
    from pet.assistant.commands import BUILTIN_SPECS, CommandState

    idle = CommandState()
    busy = CommandState(busy=True)
    idle_greyed = {spec.name for spec in BUILTIN_SPECS if spec.available(idle)}
    assert idle_greyed == {"expert", "workflow"}, (
        f"空闲时只有没有运行时的两条该灰，实际：{sorted(idle_greyed)}")
    assert all(spec.available(idle) == "" for spec in BUILTIN_SPECS
               if spec.name not in idle_greyed), "其余声明命令空闲时都得用得了"
    greyed = {spec.name for spec in BUILTIN_SPECS if spec.available(busy)}
    assert greyed == {"new", "resume", "compact", "expert", "workflow"}, (
        f"忙时应灰掉 /new /resume /compact 与两条常灰命令，实际：{sorted(greyed)}")


def test_the_busy_copy_is_one_constant_for_both_layers():
    """`/new` 忙时那句话**只有一份**（面板的常量指向内核的这一个）。

    两处各写一句的后果是漂移：候选灰掉的理由与状态行/按钮 tooltip 说的不是同一句话，
    用户看到两个说法。``tests/test_assistant_slash_ui.py`` 里另有一条断言盯着面板常量
    与这一个是**同一个字符串**（面板那一侧要建窗，所以放在界面用例里）。
    """
    from pet.assistant.commands import (
        BUILTIN_SPECS, BUSY_NEW_SESSION_REASON_COPY, CommandState,
    )

    assert BUSY_NEW_SESSION_REASON_COPY.strip()
    assert "**" not in BUSY_NEW_SESSION_REASON_COPY
    new = next(spec for spec in BUILTIN_SPECS if spec.name == "new")
    assert new.available(CommandState(busy=True)) == BUSY_NEW_SESSION_REASON_COPY


def test_a_broken_availability_hook_is_a_declaration_error():
    """钩子写错在构造期就炸：不是函数、或返回带 markdown 记号的句子，都算声明错误。

    「带记号」这条不是洁癖：钩子的返回值由调用方**原样上屏**（状态行 / 候选行第二行），
    QLabel 不渲染 markdown —— 一条 `**现在用不了**` 会原样连星号一起显示给用户。
    """
    from pet.assistant.commands import CommandRegistry, CommandSpec

    with pytest.raises(ValueError):
        CommandRegistry((CommandSpec(name="bad", title="坏", summary="钩子不是函数",
                                     available="always"),))
    with pytest.raises(ValueError):
        CommandRegistry((CommandSpec(name="noisy", title="吵", summary="带记号",
                                     available=lambda state: "**现在用不了**"),))


def test_unavailable_is_reported_after_unbound_and_before_confirm():
    """结局顺序：没接线 → 现在用不了 → 要不要确认。每一步都有它的理由。

    * 「没接上」先于「用不了」：一条还没接上的命令不该先说"现在用不了"，那是两件事；
    * 「用不了」先于「确定吗」：先问再拒是把确认框当装饰（同 `_confirm_prechecks` 的裁决）。
    """
    from pet.assistant.commands import (
        DANGER_DESTRUCTIVE, STATUS_NEEDS_CONFIRM, STATUS_UNAVAILABLE, STATUS_UNBOUND,
        CommandRegistry, CommandState, CommandSpec,
    )

    busy = CommandState(busy=True)
    unbound = CommandRegistry()
    assert unbound.invoke(unbound.parse("/new"), state=busy).status == STATUS_UNBOUND

    ran: list = []
    spec = CommandSpec(
        name="wipe", title="抹掉", summary="会丢内容",
        danger=DANGER_DESTRUCTIVE, confirm="确定抹掉吗",
        available=lambda state: "现在不能抹" if state.busy else "",
    )
    registry = CommandRegistry((spec,))
    registry.bind("wipe", lambda call: ran.append(call) or "done")

    blocked = registry.invoke(registry.parse("/wipe"), state=busy)
    assert blocked.status == STATUS_UNAVAILABLE
    assert blocked.message == "现在不能抹", "灰掉的理由要原样上屏（不是另拼一句）"
    assert ran == [], "判成用不了就一次回调都不许跑"
    # 空闲时照旧先弹确认问句：`available` 通过之后，危险闸一点都不松。
    assert registry.invoke(registry.parse("/wipe")).status == STATUS_NEEDS_CONFIRM


def test_suggest_marks_the_disabled_candidates_and_nothing_else():
    """候选里的「现在用不了」是**附加信息**：名字、顺序、分数、匹配区间一个都不变。

    不给 `state` 就完全不判（既有调用方的成本一个字节都不多付）——这也是每个字符都会
    跑的那条路径不许变慢的结构性保证（`suggest` 是第二热点）。
    """
    from pet.assistant.commands import BUILTIN_SPECS, CommandState, suggest

    idle = suggest("", state=CommandState())
    idle_disabled = {c.name: c.disabled for c in idle if c.disabled}
    assert set(idle_disabled) == {"expert", "workflow"}, idle_disabled
    assert all(c.disabled == idle_disabled.get(c.name, "") for c in idle)

    busy = suggest("", state=CommandState(busy=True))
    assert [c.name for c in busy] == [spec.name for spec in BUILTIN_SPECS]
    assert [c.score for c in busy] == [c.score for c in idle]
    disabled = {c.name: c.disabled for c in busy if c.disabled}
    assert set(disabled) == {"new", "resume", "compact", "expert", "workflow"}, disabled
    assert "还在运行" in disabled["new"]

    # 搜索路径同样只填 disabled，不改排序（打 /n 时 /new 仍是第一条）。
    assert [c.name for c in suggest("n", state=CommandState(busy=True))][0] == "new"


def test_suggest_only_judges_the_candidates_it_actually_returns():
    """只对**最终被选中的那几条**算 `available`（≤ 上限次），不对全表算。

    `suggest` 是每个字符都会跑的第二热点（`PERF-GUARDS` §7.2 #11：11.8–20 µs/字符）。
    对全表算等于给每次按键加一份与结果无关的开销，而 `limit` 之外的候选根本没上屏。
    """
    from pet.assistant.commands import CommandRegistry, CommandSpec, CommandState

    calls: list = []

    def hook(state):
        calls.append(state)
        return ""

    specs = tuple(
        CommandSpec(name=name, title=title, summary="凑数的说明", available=hook)
        for name, title in (("alpha", "甲"), ("beta", "乙"), ("gamma", "丙"), ("delta", "丁")))
    registry = CommandRegistry(specs)
    calls.clear()  # 构造期用空 state 试调过一次钩子（见 `_validate_spec`），不算在这里

    busy = CommandState(busy=True)
    picked = registry.suggest("", limit=2, state=busy)
    assert len(picked) == 2
    assert len(calls) == 2, f"只该判上屏的那 2 条，实际判了 {len(calls)} 条"
    assert registry.suggest("", state=busy) and len(calls) == 6, (
        "不给 limit 时判全部 4 条（2 + 4 = 6），仍然不是'每条都判两次'")


# --------------------------------------------------------------------------- 本轮新进场的两条


def test_the_two_new_commands_declare_their_shape():
    """`/remember` 吃一句必填的话，`/workspace` 一个字都不吃；两条都不是危险动作。

    别名纪律（取证 §4.1）：`/remember` 的别名**只有「记一下」**。「记住」这个词留给
    正文前缀「记住：…」——两个入口抢同一个词只会教坏用户（他打「/记住 x」时会以为
    走的是记忆指令，实际是个不存在的中文命令）。
    """
    from pet.assistant.commands import ARG_NONE, ARG_REQUIRED, BUILTIN_SPECS

    remember = next(spec for spec in BUILTIN_SPECS if spec.name == "remember")
    workspace = next(spec for spec in BUILTIN_SPECS if spec.name == "workspace")
    assert remember.argument_mode == ARG_REQUIRED
    assert remember.argument_hint.strip()
    assert remember.aliases == ("记一下",), remember.aliases
    assert workspace.argument_mode == ARG_NONE
    for spec in (remember, workspace):
        assert not spec.dangerous, f"/{spec.name} 不该进确认卡"
        assert spec.confirm == "", f"/{spec.name} 不是破坏性命令却写了确认问句"


def test_the_remember_word_still_belongs_to_the_text_prefix_channel():
    """「记住」两个入口各吃一个字面量，谁也不抢谁的输入。

    `/记住 x` 不是命令（别名里没有「记住」）→ 报"没有这个命令"，反而能指路；
    `记住：x` 不带前导斜杠 → 是正文，走 `parse_remember_command` 那条本地指令。
    """
    from pet.assistant.commands import KIND_COMMAND, KIND_PLAIN, KIND_UNKNOWN, parse_input

    assert parse_input("/记住 我的周报放桌面").kind == KIND_UNKNOWN
    assert parse_input("记住：我的周报放桌面").kind == KIND_PLAIN
    assert parse_input("/记一下 我的周报放桌面").kind == KIND_COMMAND
    parsed = parse_input("/remember 我的周报都放桌面")
    assert parsed.kind == KIND_COMMAND and parsed.name == "remember"
    assert parsed.argument == "我的周报都放桌面"
    assert parse_input("/workspace").name == "workspace"


# --------------------------------------------------------------------------- 成本红线

#: 微基准的采样规模：6 轮 × 3000 次交替采样（本机实测测量段 ≈0.8 s，远在 20 s 预算内）。
#: **轮数不是"多跑几次碰运气"**：背景负载只会把测量往高处推（一次抢占、一次降频、一次
#: 缓存被挤走都只会让那个数更大，不会更小），所以"多轮里的最小值"才是这台机器干净时的
#: 那个数，也正是判据真正想量的东西。
_BENCH_ROUNDS = 6
_BENCH_SAMPLES = 3000


def _bench_rows(plain_call, marked_call, rounds=_BENCH_ROUNDS, samples=_BENCH_SAMPLES):
    """交替采样 plain / marked 的逐次耗时，每轮各取中位。

    返回每轮的 ``(plain, marked, delta, ratio)``，单位 µs（``delta = marked - plain``，
    ``ratio = marked / plain``）。交替（而不是先采完一半再采另一半）是为了让两边的背景
    条件尽量落在同一段时间里，两个数才对得起"同一轮"这个说法。
    """
    rows = []
    for _ in range(rounds):
        elapsed = {"plain": [], "marked": []}
        for _ in range(samples):
            for label, call in (("plain", plain_call), ("marked", marked_call)):
                started = time.perf_counter()
                call()
                elapsed[label].append(time.perf_counter() - started)
        plain = statistics.median(elapsed["plain"]) * 1e6
        marked = statistics.median(elapsed["marked"]) * 1e6
        rows.append((plain, marked, marked - plain, marked / plain))
    return rows


def _bench_verdict(rows):
    """判决用的两个数：**两臂各取自己最干净的那一轮**（delta 取最小轮，ratio 取最小轮）。

    为什么不是"取 delta 最小的那一轮、再拿那一轮的两个中位算比值"（旧口径）：`plain` 与
    `marked` 在负载下的上移量互不相干 ⇒ "delta 最小的轮"未必是"比值最小的轮"。旧口径等于
    让比值臂的判决落在一个为**另一个**指标挑出来的样本上，靠的是抽样运气，不是产品性质。
    两臂各有各的账本、各按自己最干净的那一轮结账，这两把尺子才真的是互为保险；而每一轮
    都是同一轮里成对采的两组样本，不存在"拿 A 轮的分母配 B 轮的分子"。
    """
    return min(row[2] for row in rows), min(row[3] for row in rows)


def _bench_report(rows):
    """失败信息里逐轮摊开的读数（plain / marked / delta / ratio）。"""
    return "；".join(
        "第%d轮 plain=%.2f marked=%.2f delta=%.2f ratio=%.3f"
        % (index, plain, marked, delta, ratio)
        for index, (plain, marked, delta, ratio) in enumerate(rows, 1))


def test_suggest_state_increment_stays_under_seven_microseconds():
    """声明式可用性给**每个字符**加的成本 ≤ 7 µs（本批红线，取证 §6 #4）。

    `suggest` 是每个字符都会跑的第二热点，`/` 候选面板开着时每次 `textChanged` 都跑一次。
    钩子本身是纯函数（实测 0.2 µs/次，14 条 1 µs 上下），真贵的部分是"给用得了的候选
    也造一份新对象"——`dataclasses.replace` 在本机 2.4 µs/条，14 条就是 +9.5 µs，
    一上来就超了。所以 `suggest` **只给真的用不了的那几条造新对象**，这一条用例就是
    那个决定的机器判据。

    口径（2026-10-31 改写，两条断言与它们的两个数字 `7 µs` / `1.35` **一个都没动**）：
    同进程交替采 6 轮、每轮 3000 次逐次 `perf_counter` 差、每轮取中位；**两臂各按自己
    最干净的那一轮结账**——增量判 `6 轮里最小的 delta`，比值判 `6 轮里最小的 ratio`。
    为什么不再用"取 delta 最小的那一轮、再用那一轮的两个中位算比值"：满载全量跑时实测到
    `plain=16.7 µs / marked=23.0 µs`，delta 只有 6.3 µs（绝对值臂是绿的），可比值 1.377
    判红。根子在比值臂并不独立：`ratio ≤ 1.35` 等价于 `delta ≤ 0.35 × plain`，plain≈17 µs
    时它只允许 5.95 µs —— 比它宣称的 7 µs 还紧。于是 `plain` 与 `delta` 各自的抖动就足以
    把它推红，而那一轮偏偏是按**另一个**指标挑出来的（本机实测：plain 17.0–22.0、delta
    4.7–6.3，全是负载造成的漂移，产品增量本身没有变化）。
    另有一条不许"某一轮走运"就过关的闸：6 轮 delta 的**中位**不得超过 7 µs 的 1.5 倍
    （10.5 µs）。真正的回归在每一轮都在，它一定红；只有测量噪声才会摆出"一轮干净、其余
    轮都贵"的样子（被否实现实测 delta≈40 µs，判红见下面那条反证用例）。
    """
    from pet.assistant.commands import CommandState, suggest

    state = CommandState(busy=True)  # 最坏一档：有一条真的灰掉（要造一次新对象）
    suggest("")  # 预热：首次调用的 import/分支预测不计入
    rows = _bench_rows(lambda: suggest(""), lambda: suggest("", state=state))
    delta, ratio = _bench_verdict(rows)
    median_delta = statistics.median(row[2] for row in rows)
    assert delta <= 7.0, (
        "available(state) 给每个字符加了 %.2f µs（预算 7 µs，取 6 轮里最小的一轮）"
        "——别给用得了的候选也造新对象。%s" % (delta, _bench_report(rows)))
    assert ratio <= 1.35, (
        "marked/plain 最小比值 %.3f 超过 1.35（取 6 轮里最小的一轮）。%s"
        % (ratio, _bench_report(rows)))
    assert median_delta <= 7.0 * 1.5, (
        "6 轮 delta 的中位数 %.2f µs 超过 7 µs 的 1.5 倍：闸门不许靠某一轮走运过关。%s"
        % (median_delta, _bench_report(rows)))


def test_the_bench_reddens_on_the_rejected_all_replace_shape():
    """反证：把"给**所有**候选都造新对象"那种被否掉的实现放进来，这套测量必须判红。

    守的不是产品，而是**上面那条闸门的判别力**：判据一旦被写成"总有一轮能过"（比如只取
    最好的一轮、或者把两臂合成一条），上面那条用例就永远是绿的——那种绿不含任何信息。
    所以这里用公开 API 拼出当初被否掉的形态（同一份匹配结果 + 对**每一条**候选都
    `dataclasses.replace`），跑**同一套** `_bench_rows` / `_bench_verdict`，要求三条断言
    全部红。不改产品代码、不注册任何东西、plain 一侧与上面那条用例逐字节相同。
    """
    from dataclasses import replace

    from pet.assistant.commands import CommandState, suggest

    state = CommandState(busy=True)

    def rejected_marked():
        return tuple(
            replace(candidate, disabled=candidate.spec.available(state))
            for candidate in suggest(""))

    suggest("")  # 与上面那条用例同样的预热
    rows = _bench_rows(lambda: suggest(""), rejected_marked, rounds=3, samples=1000)
    delta, ratio = _bench_verdict(rows)
    median_delta = statistics.median(row[2] for row in rows)
    assert delta > 7.0, (
        "被否实现该超预算却判绿（最小 delta=%.2f µs ≤ 7 µs）——闸门失去判别力。%s"
        % (delta, _bench_report(rows)))
    assert ratio > 1.35, (
        "被否实现该判红却判绿（最小比值=%.3f ≤ 1.35）——闸门失去判别力。%s"
        % (ratio, _bench_report(rows)))
    assert median_delta > 7.0 * 1.5, (
        "被否实现的 delta 中位数只有 %.2f µs，没有超过 7 µs 的 1.5 倍——反离群那条闸"
        "失去判别力。%s" % (median_delta, _bench_report(rows)))


# --------------------------------------------------------------------------- 层纪律

def test_every_kind_and_status_code_is_declared():
    """`KINDS` / `STATUSES` 这两个元组是值域的**唯一声明**：解析与派发返回的每个码都必须在里面。

    这条守卫的作用不是"证明现在对"，而是防两件事：① 有人新增一个结局码却忘了登记（界面按码
    分支就会掉进 else）；② 有码只存在于文档里、实际再也走不到（死枚举）。所以这里把全部结局
    都**真的走一遍**，并要求覆盖到的集合与声明集合**相等**。

    （2026-10-31 SLASH-3 改写：原文走七种、`STATUS_UNAVAILABLE` 还不存在。声明面新增第
    八种结局码「现在用不了」（`available(state)` 判定），这条用例必须把它也真的走一遍——
    否则新码正是它要防的那种"只存在于文档里"的码。断言仍要求集合**相等**，不是放宽。
    后续新增 `STATUS_NEEDS_ARGUMENT` 时同一条判据照旧：必须真的走到。）
    """
    from pet.assistant import commands as kernel

    registry, _ = _recording_registry()
    kinds = {registry.parse(text).kind for text in ("你好", "/", "/new", "/nw")}
    assert kinds == set(kernel.KINDS), f"四态没走全：{sorted(kinds)}"

    unbound = kernel.CommandRegistry()
    boom = kernel.CommandRegistry()
    boom.bind("new", lambda call: (_ for _ in ()).throw(RuntimeError("故意失败")))
    busy = kernel.CommandState(busy=True)
    statuses = {
        registry.invoke(registry.parse("你好")).status,              # skipped
        registry.invoke(registry.parse("/")).status,                 # incomplete
        registry.invoke(registry.parse("/nw")).status,               # unknown
        registry.invoke(registry.parse("/new")).status,              # executed
        registry.invoke(registry.parse("/remember")).status,         # needs_argument
        unbound.invoke(unbound.parse("/new")).status,                # unbound
        registry.invoke(registry.parse("/clear")).status,            # needs_confirm
        boom.invoke(boom.parse("/new")).status,                      # failed
        registry.invoke(registry.parse("/new"), state=busy).status,  # unavailable
    }
    assert statuses == set(kernel.STATUSES), f"结局码没走全：{sorted(statuses)}"


def test_the_kernel_imports_no_qt_and_no_panel():
    """渲染数据要能脱离 Qt 单测：本层不许 import PySide6，也不许碰面板。"""
    source = KERNEL.read_text(encoding="utf-8")
    # 查 import 语句而不是查这个词：本模块的说明里**必须**能写"不许 import PySide6"
    # 这句话（禁掉字面量等于禁掉写这条纪律的地方）。
    assert "import PySide6" not in source and "from PySide6" not in source
    assert "from .panel" not in source and "import panel" not in source
    assert "from . import panel" not in source

    # 真跑一个干净进程：import 完之后 PySide6 / 面板都不该出现在 sys.modules 里。
    # （只查源码文本会漏掉"间接拉进来"——那正是这条要防的。）
    code = (
        "import sys\n"
        "import pet.assistant.commands\n"
        "print('qt=' + (','.join(sorted(m for m in sys.modules if m.split('.')[0] == 'PySide6')) or '-'))\n"
        "print('panel=' + str('pet.assistant.panel' in sys.modules))\n"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                          capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stderr
    assert "qt=-" in done.stdout, f"命令内核把 Qt 拉进来了：{done.stdout}"
    assert "panel=False" in done.stdout, f"命令内核把面板拉进来了：{done.stdout}"



# --------------------------------------------------------------------------- 分组元数据


#: 每条内置命令的稳定分组（界面与 /help 的唯一来源是 `CommandSpec.group`）。
EXPECTED_GROUPS = {
    "new": "会话",
    "clear": "会话",
    "history": "会话",
    "settings": "本地控制",
    "task": "任务",
    "attach": "本地控制",
    "stop": "任务",
    "retry": "任务",
    "model": "本地控制",
    "undo": "任务",
    "plan": "任务",
    "remember": "辅助",
    "workspace": "本地控制",
    "effort": "本地控制",
    "mode": "本地控制",
    "resume": "会话",
    "fork": "会话",
    "rewind": "任务",
    "compact": "任务",
    "goal": "任务",
    "locale": "本地控制",
    "expert": "辅助",
    "workflow": "辅助",
    "btw": "辅助",
    "help": "辅助",
}


def test_every_command_declares_a_stable_group():
    """分组是声明的一部分：四条稳定分组，逐条命令归属固定。"""
    from pet.assistant import commands as kernel

    assert kernel.GROUPS == ("本地控制", "会话", "任务", "辅助")
    assert {spec.name: spec.group for spec in kernel.BUILTIN_SPECS} == EXPECTED_GROUPS
    assert {spec.group for spec in kernel.BUILTIN_SPECS} == set(kernel.GROUPS)


def test_unknown_group_is_a_declaration_error():
    """写错分组名在构造期就炸，不留到界面拿到一个不认识的分组。"""
    from pet.assistant.commands import CommandRegistry, CommandSpec

    with pytest.raises(ValueError):
        CommandRegistry((CommandSpec(name="echo", title="回显", summary="把参数念一遍",
                                     group="乱写"),))


def test_candidates_expose_the_declared_group_and_argument_contract():
    """候选上的分组与参数契约和声明逐条同源（不另维护第二套）。"""
    from pet.assistant.commands import suggest

    candidates = suggest("")
    assert {c.name: c.group for c in candidates} == EXPECTED_GROUPS
    assert all(c.argument_required is c.spec.argument_required for c in candidates)
    btw = next(c for c in candidates if c.name == "btw")
    assert btw.argument_required is True
    assert btw.spec.completion_text == "/btw "


def test_help_uses_the_same_groups_in_stable_order():
    """/help 的分组与小标题直接来自 `CommandSpec.group` 与 `GROUPS`，同组内按声明顺序。"""
    from pet.assistant import commands as kernel

    text = kernel.render_help()
    headings = [f"【{group}】" for group in kernel.GROUPS]
    positions = [text.index(heading) for heading in headings]
    assert positions == sorted(positions), "帮助里的分组顺序必须与 GROUPS 一致"
    for index, group in enumerate(kernel.GROUPS):
        start = positions[index]
        end = positions[index + 1] if index + 1 < len(positions) else len(text)
        block = text[start:end]
        for spec in kernel.BUILTIN_SPECS:
            if spec.group == group:
                assert spec.label in block, f"/{spec.name} 不在自己的分组 {group} 里"
                assert spec.summary in block
    detail = kernel.render_help(name="btw")
    assert "辅助" in detail


# --------------------------------------------------------------------------- 必填参数


def test_missing_required_argument_is_not_executed_and_keeps_original_text():
    """必填参数没给：内核给需参数/未执行结局，原文留着，执行回调一次都不许跑。"""
    from pet.assistant.commands import (
        ARG_REQUIRED, STATUS_NEEDS_ARGUMENT, CommandRegistry, CommandSpec,
    )

    calls = []

    def handler(call):
        calls.append(call)
        return "ran"

    spec = CommandSpec(
        name="echo", title="回显", summary="把参数念一遍",
        argument_mode=ARG_REQUIRED, argument_hint="一句话",
    )
    registry = CommandRegistry((spec,))
    registry.bind("echo", handler)
    parsed = registry.parse("/echo   ")
    outcome = registry.invoke(parsed)

    assert outcome.status == STATUS_NEEDS_ARGUMENT
    assert outcome.name == "echo"
    assert outcome.argument == ""
    assert outcome.message and "一句话" in outcome.message
    assert outcome.text == "/echo   ", "缺参数结果必须保留用户原文"
    assert parsed.text == "/echo   "
    assert calls == [], "缺必填参数不许调用执行回调"


def test_required_argument_still_executes_when_supplied():
    """带上参数时照旧执行，结果原样带回。"""
    from pet.assistant.commands import (
        ARG_REQUIRED, STATUS_EXECUTED, CommandRegistry, CommandSpec,
    )

    spec = CommandSpec(
        name="echo", title="回显", summary="把参数念一遍",
        argument_mode=ARG_REQUIRED, argument_hint="一句话",
    )
    registry = CommandRegistry((spec,))
    registry.bind("echo", lambda call: f"ran:{call.argument}")
    outcome = registry.invoke(registry.parse("/echo 你好"))
    assert outcome.status == STATUS_EXECUTED
    assert outcome.value == "ran:你好"


def test_handler_owned_usage_keeps_the_local_hint_for_missing_required_argument():
    """声明由 handler 负责用法提示的命令：仍由 handler 给出本地用法，结局是需参数。"""
    from pet.assistant.commands import STATUS_NEEDS_ARGUMENT, CommandRegistry

    registry = CommandRegistry()
    registry.bind("remember", lambda call: "要记什么？")
    outcome = registry.invoke(registry.parse("/remember"))
    assert outcome.status == STATUS_NEEDS_ARGUMENT
    assert outcome.value == "要记什么？"
    assert outcome.message == "要记什么？"
    assert outcome.text == "/remember"
