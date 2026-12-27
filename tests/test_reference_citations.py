# -*- coding: utf-8 -*-
"""注释里的 ``file.py:N`` / ``file.py::symbol`` 引用门（审计 F12）。（以下 ``.py:`` 形态都是占位示例，citation-exempt）

背景：注释里的行号引用是唯一会自动腐烂的文档——上面插几行，引用就指向别处，而且
错得很安静（读者看到别人的一行代码，不是一片空白）。审计抽样里 100+ 处 ``file.py:1234``（占位示例，citation-exempt）
已经漂了；本轮全仓扫出 324 条，判红 136 条并逐条改成符号名或当前行。

本文件钉两件事：

1. **校验器自己的判据**（合成用例）：行号形态要「文件在、行号在范围内、行非空、
   注释里的标识符与目标行至少有一个交集」；符号形态要「目标文件里真有这个定义」；
   单冒号的符号写法判红（行号形态与符号形态共用一个冒号，读者分不清）；同一行里的
   简写续引（``window.py:458-480`` + ``:740``）按同一文件判；``citation-exempt``
   是唯一豁免口，写在那一行里。
2. **全仓绿**：``pet/`` 下每条引用都过判据，且扫描基数不能塌成 0（路径写错时
   静默通过比没有门更糟）。

门的边界：默认扫描面 = ``pet/`` + ``tests/`` + ``scripts/``。三处都是「有人会照着
引用去找代码」的面：产品注释、回归用例的取证注释、脚本的工具注释。``tests/`` 与
``scripts/`` 的引用大量指向 ``pet/`` 的实现，它们的漂移和产品注释的漂移是同一类缺陷
（读者按引用会看到别人的一行代码）。把默认面缩回去，等于让最大的一块注释面无人看管。
夹具里的合成引用（本文件临时树里的 ``window.py:400`` 之类）用行尾 ``citation-exempt``
显式豁免；**历史报告与归档目录（``docs/``、``exports/``）不在扫描面内**，它们的行号
记录的是当时那一版，本来就不该跟着现在的源码漂。

判据的边界写在 ``scripts/check_citations.py`` 的模块头：注释里没有可比对标识符的
引用只能验存在性（``unverifiable``），不判红——宁可漏，不许冤。
"""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from scripts import check_citations as citations

ROOT = Path(__file__).resolve().parents[1]


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    """在临时目录里铺一棵小仓库（``pkg/`` 为扫描根）。"""
    for name, body in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    return tmp_path


def _findings(root: Path) -> list[citations.Finding]:
    return citations.scan(root, [root / "pkg"])


def _statuses(root: Path) -> list[tuple[str, str]]:
    return [(finding.raw, finding.status) for finding in _findings(root)]


# ---------------------------------------------------------------- 行号形态
def test_accurate_line_reference_passes(tmp_path):
    root = _tree(tmp_path, {
        "pkg/window.py": """
            def _on_click(self):
                self._start_squash()
        """,
        "pkg/behavior.py": "    # 点击后 Q 弹（window.py:1 _on_click 语义）\n    VALUE = 1\n",  # citation-exempt
    })
    assert _statuses(root) == [("window.py:1", citations.STATUS_OK)]  # citation-exempt


def test_reference_to_a_blank_line_is_red(tmp_path):
    root = _tree(tmp_path, {
        "pkg/window.py": """
            def _first():
                return 1


            def _second():
                return 2
        """,
        "pkg/behavior.py": "    # 空行（window.py:4 _first 的等价物）\n    VALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert [finding.status for finding in findings] == [citations.STATUS_DRIFT]
    assert "空的" in findings[0].reason


def test_reference_out_of_range_is_red(tmp_path):
    root = _tree(tmp_path, {
        "pkg/window.py": "VALUE = 1\n",
        "pkg/behavior.py": "# 旧实现（window.py:400 语义）\nVALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert findings[0].status == citations.STATUS_DRIFT
    assert "超出文件范围" in findings[0].reason


def test_keyword_mismatch_is_red(tmp_path):
    """行号还在范围内、目标行也非空，但内容对不上——这才是最常见的漂移。"""
    root = _tree(tmp_path, {
        "pkg/window.py": """
            def request_link_anim(self):
                return None
        """,
        "pkg/behavior.py": "    # 拖拽松手（window.py:2 _on_drag_end 语义）\n    VALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert findings[0].status == citations.STATUS_DRIFT
    assert "对不上" in findings[0].reason


def test_reference_without_comparable_identifiers_is_unverifiable(tmp_path):
    """纯中文说明只能验存在性：判红会制造冤案，所以单列一类、不拦门。"""
    root = _tree(tmp_path, {
        "pkg/config.py": "VALUE = 1\n",
        "pkg/behavior.py": "# 配置（config.py:1）\nVALUE = 1\n",  # citation-exempt
    })
    assert _statuses(root) == [("config.py:1", citations.STATUS_UNVERIFIABLE)]  # citation-exempt


def test_ambiguous_bare_file_name_is_red(tmp_path):
    """``registry.py`` 有两份时不许猜一个最像的（读者按名字找会找到另一份）。"""
    root = _tree(tmp_path, {
        "pkg/a/registry.py": "VALUE = 1\n",
        "pkg/b/registry.py": "VALUE = 1\n",
        "pkg/behavior.py": "# 菜单（registry.py:1 todo_panel）\nVALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert findings[0].status == citations.STATUS_DRIFT
    assert "2 份" in findings[0].reason


def test_shorthand_continuation_inherits_the_file(tmp_path):
    """``window.py:458-480 + :740``（示例形态，citation-exempt）里的 ``:740`` 也按 window.py 判，并计入总数。"""
    root = _tree(tmp_path, {
        "pkg/window.py": """
            def _timer(self):
                return None
        """,
        "pkg/behavior.py": "    # 自己计时 + 自己排程（window.py:1 _timer + :9）\n    VALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert [finding.raw for finding in findings] == ["window.py:1", ":9"]  # citation-exempt
    assert [finding.status for finding in findings] == [citations.STATUS_OK, citations.STATUS_DRIFT]


def test_citation_exempt_is_the_only_escape_hatch(tmp_path):
    root = _tree(tmp_path, {
        "pkg/window.py": "VALUE = 1\n",
        "pkg/behavior.py": "# 历史形态（window.py:400） citation-exempt\nVALUE = 1\n",
    })
    assert _statuses(root) == [("window.py:400", citations.STATUS_EXEMPT)]  # citation-exempt


# ---------------------------------------------------------------- 符号形态
def test_symbol_reference_resolves_against_the_ast(tmp_path):
    root = _tree(tmp_path, {
        "pkg/window.py": """
            class PetWindow:
                def _on_click(self):
                    return None
        """,
        "pkg/behavior.py": """
            # 点击（window.py::PetWindow._on_click 语义）与裸名（window.py::_on_click）
            VALUE = 1
        """,
    })
    assert _statuses(root) == [
        ("window.py::PetWindow._on_click", citations.STATUS_OK),
        ("window.py::_on_click", citations.STATUS_OK),
    ]


def test_dead_symbol_reference_is_red(tmp_path):
    root = _tree(tmp_path, {
        "pkg/window.py": """
            class PetWindow:
                def _on_click(self):
                    return None
        """,
        "pkg/behavior.py": "# 点击（window.py::PetWindow._went_away）\nVALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert findings[0].status == citations.STATUS_DRIFT
    assert "没有" in findings[0].reason


def test_single_colon_symbol_is_red(tmp_path):
    """``window.py:_on_click`` 单冒号：行号形态与符号形态混写，读者分不清。（占位示例，citation-exempt）"""
    root = _tree(tmp_path, {
        "pkg/window.py": "def _on_click():\n    return None\n",
        "pkg/behavior.py": "# 点击（window.py:_on_click 同语义）\nVALUE = 1\n",  # citation-exempt
    })
    findings = _findings(root)
    assert findings[0].status == citations.STATUS_DRIFT
    assert "双冒号" in findings[0].reason


# ---------------------------------------------------------------- 门的形状
def test_check_mode_exits_non_zero_on_drift(tmp_path, capsys):
    root = _tree(tmp_path, {
        "pkg/window.py": "VALUE = 1\n",
        "pkg/behavior.py": "# 旧实现（window.py:400 语义）\nVALUE = 1\n",  # citation-exempt
    })
    assert citations.main(["--check", "--root", str(root), "pkg"]) == 1
    assert "判红 1" in capsys.readouterr().out


def test_check_mode_exits_zero_when_clean(tmp_path, capsys):
    root = _tree(tmp_path, {
        "pkg/window.py": "VALUE = 1\n",
        "pkg/behavior.py": "# 配置（window.py:1）\nVALUE = 1\n",  # citation-exempt
    })
    assert citations.main(["--check", "--root", str(root), "pkg"]) == 0
    assert "判红 0" in capsys.readouterr().out


def test_default_roots_cover_the_product_and_the_evidence_surfaces():
    """默认面必须同时覆盖产品与取证（测试/脚本）三处，且三处都真的在盘上。"""
    assert tuple(citations.DEFAULT_ROOTS) == ("pet", "tests", "scripts")
    for name in citations.DEFAULT_ROOTS:
        assert (ROOT / name).is_dir(), f"默认扫描根 {name} 不存在"


def test_repository_default_surface_has_no_drift():
    """默认面（``pet/`` + ``tests/`` + ``scripts/``）：判红必须为 0。

    基数下限按"三个根加起来"钉：路径写错或某个根被悄悄摘掉时，扫描基数会塌下来，
    而塌掉的扫描面永远判绿——那比没有门更糟。
    """
    findings = citations.scan(ROOT, [ROOT / name for name in citations.DEFAULT_ROOTS])
    counts = citations.summarize(findings)
    assert counts["total"] > 500, f"只扫到 {counts['total']} 条引用，扫描面大概是错的"
    assert counts[citations.STATUS_OK] > 400, f"通过数只有 {counts[citations.STATUS_OK]}，判据大概是退化了"
    drift = [f"{finding.source}:{finding.lineno} {finding.raw} → {finding.reason}"
             for finding in findings if finding.is_drift]
    assert drift == [], "注释引用漂了（改成 path.py::symbol 或当前行）：\n" + "\n".join(drift)  # citation-exempt


def test_a_drift_inside_the_tests_root_is_caught(tmp_path):
    """回归：取证面（``tests/``-style 根）里的漂移也要判红——过去这里是不扫的。"""
    root = _tree(tmp_path, {
        "tests/pkg/window.py": "VALUE = 1\n",
        "tests/pkg/probe.py": "# 旧实现（window.py:400 _on_click 语义）\nVALUE = 1\n",  # citation-exempt
    })
    (root / "pet").mkdir(exist_ok=True)
    findings = citations.scan(root, [root / "tests"])
    assert [finding.status for finding in findings] == [citations.STATUS_DRIFT]


def test_the_exempt_marker_is_local_to_its_line(tmp_path):
    """豁免写在某一行的注释里，只豁免**那一行**——下一行同样的引用照样判红。"""
    root = _tree(tmp_path, {
        "pkg/window.py": "VALUE = 1\n",
        # 一个源码行装两行夹具：行内记号只豁免**夹具里那一行**，第二行照样判红
        "pkg/behavior.py": "# 历史形态（window.py:400） citation-exempt\n"
                           "# 同一句引用挪到下一行（window.py:400）\n"  # citation-exempt
    })
    assert [finding.status for finding in _findings(root)] == [
        citations.STATUS_EXEMPT, citations.STATUS_DRIFT,
    ]


@pytest.mark.parametrize("raw, expected", [
    ("window.py:458", ("window.py", 458, 458)),
    ("window.py:458-480", ("window.py", 458, 480)),
    ("pet/window.py::PetWindow._pick", ("pet/window.py", 0, 0)),
])
def test_reference_sites_parse_the_known_forms(raw, expected):
    sites = citations.reference_sites(f"见 {raw} 处的实现")
    assert len(sites) == 1
    _offset, path, text, _symbol, start, end, _single = sites[0]
    assert (path, start, end) == expected
    assert text == raw
