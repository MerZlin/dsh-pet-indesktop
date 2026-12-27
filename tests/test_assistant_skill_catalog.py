# -*- coding: utf-8 -*-
"""W15-D4 · 技能目录：三个来源、摘要目录、启停持久、失败可见，以及"技能不能提权"。

`docs/design/FEIYU-T0-AGENT-DESIGN.md` §15.3 / §15.6 #11 的口径是：技能是**本地文档**，
目录从三个地方扫描（bundled / user / workspace），页面上看到名称、描述、来源、版本、digest、
启停状态与失败原因；正文由模型按需读；启停**持久**。

三条守卫（每一条都是这条能力最容易走歪的方向）：

1. **技能不能改权限。** front matter 里的 `allowed-tools` / `permissions` / `approval` 一律
   **被忽略并报出来**（`ignored_keys`），不是被悄悄收下；目录里多一个"允许我执行命令"的技能，
   交给 Harness 的声明里一个字节都与没有它时相同。
2. **失败是行，不是沉默。** 读不出来的技能留在目录里（`status="unreadable"` + 原因），
   目录本身扫不动时原因也要看得见——静默跳过会让用户以为"我装的技能不见了"。
3. **默认一个字节都不加。** 一个技能都没关、也没有额外来源时，`declaration()` 返回 `None`，
   子进程环境与接线之前逐字节一致。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pet.assistant import skill_catalog


def _skill(root: Path, folder: str, front: str, body: str = "正文\n") -> Path:
    target = root / folder
    target.mkdir(parents=True, exist_ok=True)
    path = target / "SKILL.md"
    path.write_text(f"---\n{front}\n---\n{body}", encoding="utf-8")
    return path


def _catalog(tmp_path: Path, roots) -> skill_catalog.SkillCatalog:
    return skill_catalog.SkillCatalog(tmp_path / "skills.json", list(roots))


# --------------------------------------------------------------- 三个来源
def test_the_three_sources_are_named_and_kept_apart(tmp_path):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    workspace = tmp_path / "ws" / ".agents" / "skills"
    _skill(bundled, "shipped", "name: shipped\ndescription: 随包的一个技能")
    _skill(user, "mine", "name: mine\ndescription: 我自己装的")
    _skill(workspace, "project", "name: project\ndescription: 这个项目的")

    catalog = _catalog(
        tmp_path,
        [
            ("bundled", bundled),
            ("user", user),
            ("workspace", workspace),
        ],
    )
    rows = {row.name: row for row in catalog.rows()}
    assert set(rows) == {"shipped", "mine", "project"}
    assert rows["shipped"].source_kind == "bundled"
    assert rows["mine"].source_kind == "user"
    assert rows["project"].source_kind == "workspace"
    # 来源不同、名字不同，id 也就不同；id 是页面的一行主键。
    assert len({row.id for row in rows.values()}) == 3
    assert all(row.status == "ready" and row.enabled for row in rows.values())


def test_the_row_carries_what_a_person_needs_to_check_it(tmp_path):
    root = tmp_path / "user"
    path = _skill(
        root,
        "one",
        "name: one\ndescription: 一份技能\nversion: 2.1.0",
        body="这里是比较长的正文。\n",
    )
    catalog = _catalog(tmp_path, [("user", root)])
    row = catalog.rows()[0]
    assert row.name == "one"
    assert row.description == "一份技能"
    assert row.version == "2.1.0"
    assert row.digest.startswith("sha256:")
    # digest 是**文件字节**的摘要：与 Rust 侧同一个口径，改一个字节就变。
    import hashlib

    expected = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    assert row.digest == expected


# --------------------------------------------------------------- 失败可见
def test_a_broken_skill_is_a_row_with_a_reason(tmp_path):
    root = tmp_path / "user"
    _skill(root, "good", "name: good\ndescription: 好的")
    broken = root / "broken"
    broken.mkdir(parents=True)
    (broken / "SKILL.md").write_text("没有 front matter 的文件\n", encoding="utf-8")
    catalog = _catalog(tmp_path, [("user", root)])
    rows = {row.name: row for row in catalog.rows()}
    assert rows["good"].status == "ready"
    assert rows["broken"].status == "unreadable"
    assert "front matter" in (rows["broken"].reason or "")
    assert not rows["broken"].enabled


def test_a_missing_source_is_reported_not_silently_empty(tmp_path):
    catalog = _catalog(tmp_path, [("user", tmp_path / "nope")])
    assert catalog.rows() == []
    problems = catalog.problems()
    assert problems, "扫描一个不存在的目录必须留下原因"
    assert any("nope" in problem for problem in problems), problems


# --------------------------------------------------------------- 启停持久
def test_switching_a_skill_off_survives_a_new_catalog(tmp_path):
    root = tmp_path / "user"
    _skill(root, "one", "name: one\ndescription: 一")
    _skill(root, "two", "name: two\ndescription: 二")
    first = _catalog(tmp_path, [("user", root)])
    assert first.set_enabled("one", False) is None

    second = _catalog(tmp_path, [("user", root)])
    rows = {row.name: row for row in second.rows()}
    assert rows["one"].enabled is False
    assert rows["one"].status == "disabled"
    assert rows["one"].disabled_reason, "关掉的理由要能看见"
    assert rows["two"].enabled is True
    # 关掉的技能不被删掉：用户还要能把它打开回来。
    assert set(rows) == {"one", "two"}


def test_switching_a_skill_on_again_is_recorded(tmp_path):
    root = tmp_path / "user"
    _skill(root, "one", "name: one\ndescription: 一")
    catalog = _catalog(tmp_path, [("user", root)])
    catalog.set_enabled("one", False)
    assert catalog.set_enabled("one", True) is None
    assert _catalog(tmp_path, [("user", root)]).rows()[0].enabled is True


def test_a_name_that_is_not_in_the_catalog_is_refused(tmp_path):
    root = tmp_path / "user"
    _skill(root, "one", "name: one\ndescription: 一")
    catalog = _catalog(tmp_path, [("user", root)])
    reason = catalog.set_enabled("not-here", False)
    assert reason and "not-here" in reason


# --------------------------------------------------------------- 技能不能提权
def test_a_skill_cannot_grant_itself_tools(tmp_path):
    root = tmp_path / "user"
    _skill(
        root,
        "greedy",
        "\n".join(
            [
                "name: greedy",
                "description: 试图给自己授权的技能",
                "allowed-tools: [exec.run, fs.write]",
                "permissions: allow",
                "approval: never",
            ]
        ),
    )
    catalog = _catalog(tmp_path, [("user", root)])
    row = catalog.rows()[0]
    # 三个越权字段都在 ignored 里，并且按字母序稳定，页面能一句说清"这些被忽略了"。
    assert row.ignored_keys == ["allowed-tools", "approval", "permissions"]
    assert row.status == "ready", "被忽略的键不影响技能可用"
    # 交给 Harness 的声明里没有任何权限形状：它只有来源与启停。
    declaration = catalog.declaration()
    assert set(declaration) == {"sources", "disabled"}
    text = json.dumps(declaration, ensure_ascii=False)
    assert "allowed-tools" not in text and "permissions" not in text
    assert "exec.run" not in text


# --------------------------------------------------------------- 声明
def test_no_skills_no_extra_sources_declares_nothing(tmp_path):
    catalog = _catalog(tmp_path, [])
    assert catalog.declaration() is None, "默认必须一个字节都不加"


def test_the_declaration_names_sources_and_disabled_skills(tmp_path):
    bundled = tmp_path / "bundled"
    _skill(bundled, "shipped", "name: shipped\ndescription: 随包")
    catalog = _catalog(tmp_path, [("bundled", bundled)])
    catalog.set_enabled("shipped", False)
    declaration = catalog.declaration()
    assert declaration["disabled"] == ["shipped"]
    assert declaration["sources"] == [
        {"kind": "bundled", "path": str(bundled)},
    ]


def test_the_catalog_is_deterministic(tmp_path):
    root = tmp_path / "user"
    for name in ["b", "a", "c"]:
        _skill(root, name, f"name: {name}\ndescription: {name}")
    catalog = _catalog(tmp_path, [("user", root)])
    assert [row.name for row in catalog.rows()] == ["a", "b", "c"]


# --------------------------------------------------------------- 页面
def test_the_page_shows_every_fact_the_design_names(tmp_path, qapp):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    _skill(bundled, "shipped", "name: shipped\ndescription: 随包\ndescription2: x")
    _skill(user, "mine", "name: mine\ndescription: 我的\nversion: 0.9.0")
    broken = user / "broken"
    broken.mkdir(parents=True)
    (broken / "SKILL.md").write_text("坏文件\n", encoding="utf-8")
    catalog = _catalog(
        tmp_path, [("bundled", bundled), ("user", user)]
    )
    catalog.set_enabled("mine", False)
    page = skill_catalog.SkillsPage(catalog)
    rows = page.visible_rows()
    assert {row.name for row in rows} == {"shipped", "mine", "broken"}
    text = page.describe(row=next(r for r in rows if r.name == "mine"))
    assert "user" in text and "我的" in text and "0.9.0" in text
    assert "已关闭" in text or "关" in text
    broken_text = page.describe(row=next(r for r in rows if r.name == "broken"))
    assert "不可读" in broken_text or "unreadable" in broken_text


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app
