# -*- coding: utf-8 -*-
"""A10：Rust 认的搜索后端 ↔ 产品声明得出的后端，差集只能是"有理由的不提供"。

问题形状（`A10`）：Rust 的 `SearchBackendKind::parse` 认 5 个字符串（4 个后端，含一个
别名），产品的声明表只给出 3 个 JSON 后端 + 3 个宿主协助引擎。"Rust 认、产品不声明"
的那一格从前既不是判据也不是注释，只能靠人眼比——`searxng`（含别名 `searx`）就住在那条
缝里。这一批把裁决写成产品读得到的常量
（`harness_session.HARNESS_WEB_SEARCH_UNAVAILABLE`），本文件是它的守卫：

1. **正向**：Rust 接受的每个字符串，它的后端要么在产品表里，要么在理由表里。差集为空。
   别名不另立裁决——别名继承它那个后端的裁决（`searx` → `searxng`）。
2. **反向**：产品敢声明的每个 JSON 后端，Rust 必须认（否则声明出去必然被拒）。
3. **理由表自身的诚实**：键必须是 Rust 真认的后端名，且不得与产品表重叠——"不提供"
   不能拿来盖住一个其实提供的后端，也不能凭空空降一个 Rust 不认的名字。
4. **设置页 ⊂ 声明面**：用户在下拉里能选到的每个引擎，都必须能被声明（JSON 后端或宿主
   协助引擎），否则那个选项就是个只会产出"不可用"的假开关。
5. **配置形状**：`WebSearchSettings` 没有能填地址的字段 ⇒ 每个 JSON 后端的端点是产品写死
   的常量 ⇒ 自托管的 `searxng` 这一代给不出地址。理由是**机检**的：谁哪天加了 endpoint
   字段，第 5 条就红，`searxng` 的裁决必须重新做，而不是让旧理由继续躺着。
6. **理由有消费者**：手改配置成 `searxng` 时，那句"不可用"要说出理由本身。

判据读的是 `crates/pet-tools/src/web.rs` 的源码（不是第二份字符串表）：把 Rust 接受的
名字抄一份到 Python 就是第三份真源，正是这一批要消掉的东西。Rust 源码不在这台机器的
预期位置时这几条静态判据 skip（产品侧那几条照跑）；本文件不把它们当绿。
"""
from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path

import pytest

from pet.assistant import harness_session as session_mod
from pet.chat import models as chat_models

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Rust 源码相对仓库根的路径（`crates/` 那一棵）。
WEB_RS = Path("crates") / "pet-tools" / "src" / "web.rs"

#: 找 Rust 仓库的几个位置，按顺序试。`PET_HARNESS_SOURCE` 显式给了就只认它——这个名字
#: 是全仓既有的那一个（`tests/test_harness_packaging.py` 也用它指向同一棵树），不为同一
#: 个事实再发明第二个环境变量。
HARNESS_SRC_CANDIDATES = (
    REPO_ROOT,
    REPO_ROOT.parent / "dsh-pet-4.5",
    REPO_ROOT.parent / "dsh-pet-4.5" / "worktrees" / "harness-4.5",
    REPO_ROOT.parent / "harness",
)


def harness_web_rs() -> Path:
    """`crates/pet-tools/src/web.rs` 的绝对路径；找不到就 skip（并列出试过的位置）。"""
    override = os.environ.get("PET_HARNESS_SOURCE", "").strip()
    roots = (Path(override),) if override else HARNESS_SRC_CANDIDATES
    tried: list[str] = []
    for root in roots:
        candidate = root / WEB_RS
        tried.append(str(candidate))
        if candidate.is_file():
            return candidate
    pytest.skip("找不到 Rust 侧 web.rs（这几个位置都没有）：" + " / ".join(tried))


def _comment_free(source: str) -> str:
    """去掉注释。

    Rust 的文档注释里出现过 `=>` 和反引号包着的 flag（`web.rs` 描述 `supported()` 的那段
    就是），不去掉会把注释读成代码——判据要读的是**编译进二进制的那份表**。
    """
    without_block = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return "\n".join(
        line for line in without_block.splitlines()
        if not line.lstrip().startswith("//"))


def _block(source: str, header: str) -> str:
    """`header` 之后的第一个大括号块（含嵌套）的**内部**文本。"""
    start = source.index(header)
    opening = source.index("{", start)
    depth = 0
    for index in range(opening, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[opening + 1:index]
    raise AssertionError(f"{header} 的大括号没有闭合：判据读不懂这份源码，不许当成通过")


#: `"a" | "b" => Some(SearchBackendKind::Variant)`：一个 match 臂接受的全部拼写。
_MATCH_ARM = re.compile(
    r'(?P<names>"[^"]*"(?:\s*\|\s*"[^"]*")*)\s*=>\s*Some\(SearchBackendKind::(?P<variant>\w+)\)')
#: `SearchBackendKind::Variant => "canonical"`：后端名的正拼写（`as_str`）。
_AS_STR_ARM = re.compile(r'SearchBackendKind::(?P<variant>\w+)\s*=>\s*"(?P<name>[^"]*)"')


def rust_backend_names(source: str) -> tuple[dict[str, str], dict[str, str]]:
    """`(拼写 → 变体名, 变体名 → 正拼写)`，都从 `impl SearchBackendKind` 里读出来。"""
    impl = _block(_comment_free(source), "impl SearchBackendKind {")
    assert "fn parse(" in impl, "`impl SearchBackendKind` 里找不到 `fn parse`：判据读错了解析面"
    parse_body = _block(impl, "fn parse(")
    as_str_body = _block(impl, "fn as_str(")
    spellings: dict[str, str] = {}
    for match in _MATCH_ARM.finditer(parse_body):
        variant = match.group("variant")
        for spelling in re.findall(r'"([^"]*)"', match.group("names")):
            spellings[spelling] = variant
    canonical = {
        match.group("variant"): match.group("name")
        for match in _AS_STR_ARM.finditer(as_str_body)
    }
    assert spellings, "`SearchBackendKind::parse` 里一个后端名都没读出来"
    assert canonical, "`SearchBackendKind::as_str` 里一个正拼写都没读出来"
    unknown = sorted(set(spellings.values()) - set(canonical))
    assert not unknown, f"这几个变体在拼写表里有、在 as_str 里没有：{unknown}"
    return spellings, canonical


def declared_names() -> set[str]:
    """产品**能声明**的全部引擎名（JSON 后端 + 宿主协助的抓取式引擎）。"""
    return set(session_mod.HARNESS_WEB_SEARCH_BACKENDS) | set(
        session_mod.HARNESS_WEB_SEARCH_HOST_ENGINES)


# --------------------------------------------------------------- 1 正向：差集
def test_every_spelling_rust_accepts_is_declared_or_explicitly_not_offered():
    """Rust 认的每个拼写，它的后端要么能被声明，要么有一条写下来的"不提供"理由。

    失败信息直接给出差集：`{拼写: 后端名}`。"没有差集"这件事只能由这里说话，不能由
    某处注释说话——注释不会因为 Rust 加了一个后端而变红。
    """
    spellings, canonical = rust_backend_names(harness_web_rs().read_text(encoding="utf-8"))
    provided = declared_names()
    unavailable = session_mod.HARNESS_WEB_SEARCH_UNAVAILABLE
    gap = {
        spelling: canonical[variant]
        for spelling, variant in spellings.items()
        if canonical[variant] not in provided and canonical[variant] not in unavailable
    }
    assert not gap, (
        f"这些引擎 Rust 认、产品却没声明也没有理由：{gap}。"
        "要么补进 HARNESS_WEB_SEARCH_BACKENDS，要么在 "
        "HARNESS_WEB_SEARCH_UNAVAILABLE 里写清为什么这一代不提供")


# --------------------------------------------------------------- 2 反向
def test_every_declared_json_backend_is_one_rust_can_read():
    """产品敢声明的 JSON 后端，Rust 必须认得（否则声明一出去就被拒成 `unsupported`）。"""
    spellings, _canonical = rust_backend_names(
        harness_web_rs().read_text(encoding="utf-8"))
    unknown = sorted(set(session_mod.HARNESS_WEB_SEARCH_BACKENDS) - set(spellings))
    assert not unknown, f"产品声明了 Rust 不认的后端：{unknown}"


# --------------------------------------------------------------- 3 理由表自己
def test_the_not_offered_table_only_holds_real_rust_names_the_product_omits():
    """理由表的键必须是 Rust 真认的后端名，且不能与产品表重叠。"""
    _spellings, canonical = rust_backend_names(
        harness_web_rs().read_text(encoding="utf-8"))
    unavailable = set(session_mod.HARNESS_WEB_SEARCH_UNAVAILABLE)
    real = set(canonical.values())
    assert not (unavailable - real), (
        f"理由表里有 Rust 不认的名字：{sorted(unavailable - real)}")
    assert not (unavailable & declared_names()), (
        f"这些后端产品其实声明了，不该出现在'不提供'表里："
        f"{sorted(unavailable & declared_names())}")
    for name, reason in session_mod.HARNESS_WEB_SEARCH_UNAVAILABLE.items():
        assert len(reason.strip()) > 40, (
            f"{name} 的'不提供'理由只有一句话那么短，等于没写：{reason!r}")


# --------------------------------------------------------------- 4 设置页 ⊂ 声明面
def test_every_engine_the_settings_page_offers_can_be_declared():
    """下拉里能选到的引擎，必须落在三张表之一里；否则那个选项永远只会产出"不可用"。"""
    offered = set(chat_models.WEB_SEARCH_ENGINES)
    covered = declared_names() | set(session_mod.HARNESS_WEB_SEARCH_UNAVAILABLE)
    orphans = sorted(offered - covered)
    assert not orphans, (
        f"设置页能选、但没有任何声明路径的引擎：{orphans}（要么接上，要么从下拉里去掉）")
    # 两张产品表不许重叠：同一个名字既是 JSON 后端又是抓取引擎，声明形状就会自相矛盾。
    both = set(session_mod.HARNESS_WEB_SEARCH_BACKENDS) & set(
        session_mod.HARNESS_WEB_SEARCH_HOST_ENGINES)
    assert not both, f"这两张表不该共享名字：{sorted(both)}"


# --------------------------------------------------------------- 5 配置形状
#: `WebSearchSettings` 上若是出现这类字段，自建实例就成了"用户能填的配置"，
#: `searxng` 的裁决（"产品给不出地址"）随即失效，必须重新做。
_ADDRESSY_FIELD_HINTS = ("endpoint", "url", "base", "host", "instance")


def test_the_settings_shape_cannot_address_a_user_hosted_backend():
    """产品没有"填一个实例地址"的地方 ⇒ 不提供 `searxng` 的理由是结构性的，不是没排期。

    这条判据的作用是**让理由过期**：谁给 `WebSearchSettings` 加了 endpoint/base_url，
    这里立刻红，`searxng` 该不该接通就要重判，而不是让一句旧理由继续挡着。
    """
    fields = {field.name for field in dataclasses.fields(chat_models.WebSearchSettings)}
    addressy = sorted(
        name for name in fields
        if any(hint in name.lower() for hint in _ADDRESSY_FIELD_HINTS))
    assert not addressy, (
        f"设置形状里出现了可填地址的字段 {addressy}："
        "自托管实例（searxng）现在有了配置入口，"
        "HARNESS_WEB_SEARCH_UNAVAILABLE 的那条裁决必须重做（不能继续写'给不出地址'）")
    # 声明表里的端点因此只能是产品常量：引擎名 → 常量 URL，中间没有用户输入。
    for engine, endpoint in session_mod.HARNESS_WEB_SEARCH_BACKENDS.items():
        assert isinstance(endpoint, str) and endpoint.startswith("https://"), (
            f"{engine} 的端点不是一条写死的 https 常量：{endpoint!r}")


# --------------------------------------------------------------- 6 理由有消费者
class _Web:
    enabled = True
    engine = "searxng"
    api_key = ""
    api_key_ref = "websearch/api"
    max_results = 5

    def resolve_api_key(self):
        return ""


class _Settings:
    web_search = _Web()


class _Config:
    def chat_settings(self):
        return _Settings()

    def get(self, key, default=None):
        return default


def test_a_hand_written_searxng_engine_says_why_it_is_not_offered():
    """手改配置成 `searxng` 时，用户读到的不能只是"这个引擎不认识"。

    判据同时钉住"理由表真的被产品读了"：常量没人读就是一条注释的另一种写法。
    """
    facts = session_mod.web_tool_facts(_Config(), read_secret=False)
    assert facts.declaration is None, facts
    assert facts.search_state == "不可用", facts
    assert "searxng" in facts.search_detail, facts.search_detail
    reason = session_mod.HARNESS_WEB_SEARCH_UNAVAILABLE["searxng"]
    # 理由的第一句（去掉行内代码标记之后）必须原样出现在给用户看的那句话里。
    headline = reason.split("，")[0].replace("`", "")
    assert headline in facts.search_detail.replace("`", ""), (
        f"理由没有到达用户：{facts.search_detail}")
