# -*- coding: utf-8 -*-
"""出网缝守卫：chat 的联网工具只允许有一个可拦截的出口。

2026-10-31（4.5.0 收口阶段 C 实测）：`pet/chat/network_policy.py` 把网页抓取改成
`build_opener(...).open(request)` 之后，验收 A 层那个只替换
`urllib.request.urlopen` 的传输替身当场失效 —— `A-WEB-01` 的 `web_search` 真的
走到了外网并卡满 60 s（`tool_timeout`），而"没有产生未登记的外部主机请求"这条
断言仍然是绿的（替身根本没被调用，`blocked` 列表空）。**度量假绿比缺陷本身更糟。**

这里钉四件事：

1. **解析缝**：`network_policy.RESOLVER` 是模块级的，默认就是系统解析器；
   验收/测试替换它就等于"本进程不做任何外部解析"。产品语义与代理契约不变。
2. **拨号缝**：`network_policy._open` 是唯一真正把请求发出去的地方；替换它就等于
   "本进程不发任何请求"，而 opener 的构造（钉地址、代理、TLS 上下文）仍然走真代码。
3. **搜索 API 的 POST 与 GET 共用同一个拨号缝**：以前 POST 自己
   `urllib.request.urlopen`，那是第二处出网点，验收层只能拦到一处。
4. **静态守卫**：`pet/chat/` 里除 `network_policy.py` 之外，任何模块都不许自己
   造 opener 拨号；`web_search.py` 也不许自己 `urlopen`。这两条能在**没跑任何场景**
   的情况下发现"缝又被人绕过去了"。
5. **豁免必须写明理由**：`pet/` 顶层那唯一一处基线豁免（`pet/updater.py`）不许只写
   "只许变少"——必须逐条写清"哪一条语义并进 `network_policy` 的缝就会丢"，而且每条
   理由都要能在当前树里复核到锚点。理由缺失或锚点失效 = 当场红，强制重新判断，
   防止豁免变成"没人知道为什么存在、也没人敢删"的死账。
"""

from __future__ import annotations

import ast
import socket
import urllib.request
from pathlib import Path

import pytest

from pet.chat import network_policy as np

REPO = Path(__file__).resolve().parents[1]
PET = REPO / "pet"
POLICY = PET / "chat" / "network_policy.py"
BACKLOG = REPO / "docs" / "BACKLOG.md"

#: `pet/` 顶层本来就自己造 opener 拨号的模块。值是该文件里"造 opener 再拨号"的处数
#: ——**只许少，不许新增**。
#:
#: 为什么这条豁免**必须**存在（不是偷懒留着）：`pet/updater.py::trusted_urlopen` 要的是
#: "跟重定向但每一跳都验白名单"——`network_policy` 只有「完全不跟」与「urllib 原样跟、
#: 零校验」两种，没有第三种；而且 `fetch(pin=True)` 在配了系统代理时直接拒绝
#: （`web_proxy_unsupported`），更新清单在本仓实测**只有走代理才通**；信任锚也不同
#: （urllib 默认上下文 = 系统证书 store，`network_policy` = certifi）。逐条理由与锚点见
#: 下面的 `_TOP_LEVEL_DIAL_EXEMPTIONS`，下一版处置见 `docs/BACKLOG.md`。
_TOP_LEVEL_DIAL_BASELINE = {"pet/updater.py": 1}

#: 每条豁免**必须**在这里给出"为什么不能直接改用 `network_policy` 的缝"。
#: 结构固定三项：``why``（哪几条语义并不过去，必须点名到具体保护）、``anchors``
#: （``(相对路径, 文件里必须出现的字符)``：理由不是散文，要能在当前树复核到）、
#: ``backlog``（下一版处置写在 `docs/BACKLOG.md` 的哪一节，用该节里出现的字串定位）。
#: 键集合必须与 `_TOP_LEVEL_DIAL_BASELINE` 完全相等：多写 = 理由没人用，少写 = 豁免没理由。
#: 另外 `_REQUIRED_ANCHOR_TOKENS` 里那几个符号是"这条豁免凭什么存在"的**结构性依据**，
#: 必须始终留在锚点集合里——重构把它们改名/删掉时守卫要红，逼下一个人重新判断，
#: 而不是把理由一起悄悄删掉。
_TOP_LEVEL_DIAL_EXEMPTIONS: dict[str, dict] = {
    "pet/updater.py": {
        "why": (
            "它要的不是网页读取，是「更新器 + 素材包下载」这一条链路，四条既有保护里"
            "有两条 network_policy 的缝根本表达不了、一条会把它整个拒掉："
            "① **逐跳重定向白名单**：`_TrustedRedirect` 对每个 Location 重跑 "
            "https + `_TRUSTED_ASSET_HOSTS`（github.com 还要 `/<repo>/` 路径前缀），"
            "而 network_policy 只有「完全不跟」（pin 路径的 `_NoRedirect`）与"
            "「urllib 原样跟、零校验」（`redirects=True`）两种，没有「跟但逐跳白名单」这第三种；"
            "② **信任锚**：updater 用 urllib 默认上下文 = 系统证书 store"
            "（本机 90 个 CA），network_policy 走 `ssl_context()` → `_make_ssl_context` → "
            "certifi（118 个 CA，与系统 store 只交集 27 个），并入等于把企业 MITM 根证书"
            "那 61 个根换掉，这类机器上更新下载立刻失败；"
            "③ **代理**：`fetch(pin=True)` 在配了系统代理时明确抛 `web_proxy_unsupported`，"
            "而本仓实测更新清单只有走代理才通（更新里的 jsdelivr 三个镜像直连全败），"
            "并入 = 代理用户再也检查不到更新；"
            "④ **打包变体**：`pet.chat` 在 no-chat 产物里被 `--exclude-module` 排除，"
            "而 `pet/updater.py` 在 `pet/app.py` 的模块级 import 链上，"
            "并入会在无 chat 变体里把导入期变成断点；"
            "⑤ **流式与续传**：安装包上限 1 GiB、素材分件上限 4 GiB，updater/"
            "pack_download 是边收边算 SHA-256 写 .part 且支持 Range 续传，"
            "network_policy 的 read_body 是累积到内存（默认上限 2 MiB）且无 Range 语义。"
            "结论：并进 network_policy 不是「少一个缝」，是拿掉②③并新增一条不存在的语义。"
            "4.5 B5 之后重定向策略的**本体**已经收进网络公共层（"
            "`pet/http_util.SafeRedirectHandler`：限跳数、禁 https→http 降级、跨源剥敏感头），"
            "`_TrustedRedirect` 只剩「把 https + 可信主机这一条接上去」，①②③④⑤仍成立："
            "例外豁免仍由它自己持有（它不并进 network_policy 的缝）。"
        ),
        "anchors": (
            ("pet/updater.py", "_TrustedRedirect"),
            ("pet/updater.py", "_TRUSTED_ASSET_HOSTS"),
            ("pet/updater.py", "_MAX_DOWNLOAD_BYTES"),
            ("pet/chat/network_policy.py", "web_proxy_unsupported"),
            ("pet/chat/network_policy.py", "_make_ssl_context"),
            ("pet/chat/providers.py", "certifi.where()"),
            ("pet/pack_download.py", "trusted_urlopen"),
            ("pet/pack_download.py", "_MAX_PART_BYTES"),
            ("pet/app.py", "from . import updater"),
            ("scripts/build_onedir.ps1", "'--exclude-module', 'pet.chat'"),
        ),
        "backlog": "pet/updater.py",
    },
}

#: 每个豁免"凭什么存在"的结构性依据：这些符号必须始终是它的锚点之一。
#: 名字真的要改时，改这里 + 在报告里重新判定一次豁免，而不是让理由静默失效。
_REQUIRED_ANCHOR_TOKENS = {
    "pet/updater.py": ("_TrustedRedirect", "web_proxy_unsupported", "certifi.where()"),
}


# ---------------------------------------------------------------- AST 守卫

def _is_build_opener(node) -> bool:
    """`build_opener(...)` / `urllib.request.build_opener(...)` 形态。"""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "build_opener"
    return isinstance(func, ast.Attribute) and func.attr == "build_opener"


def _dial_sites(path: Path) -> list:
    """文件里"自己造 opener 然后自己拨号"的位置：行号 + 源码片段。

    两种形态都算：链式 `build_opener(...).open(...)`，以及先赋值再
    `变量.open(...)`（后者正是"看起来没写 build_opener"的绕法）。
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:  # 语法坏掉的文件交给别的门禁，这里不猜
        return []
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            if _is_build_opener(value):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        names.add(target.id)
    sites = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "open":
            continue
        receiver = func.value
        if _is_build_opener(receiver) or (isinstance(receiver, ast.Name) and receiver.id in names):
            sites.append((node.lineno, ast.unparse(func)))
    return sorted(sites)


def test_chat_package_never_builds_an_opener_of_its_own():
    """`pet/chat/` 只有一个模块可以造 opener：`network_policy`。"""
    offenders = {}
    for path in sorted((PET / "chat").rglob("*.py")):
        if path == POLICY or "__pycache__" in path.parts:
            continue
        sites = _dial_sites(path)
        if sites:
            offenders[path.relative_to(REPO).as_posix()] = sites
    assert offenders == {}, (
        "这些模块自己造 opener 拨号，绕过了 network_policy 的唯一出网缝："
        f"{offenders}")


def test_web_tools_module_has_no_urlopen_of_its_own():
    """`web_search.py` 是联网工具的实现：搜索与抓取都必须经 `network_policy`。"""
    path = PET / "chat" / "web_search.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    hits = sorted(
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr == "urlopen")
    assert hits == [], (
        "web_search.py 又自己拨号了（第 "
        f"{hits} 行）：搜索/抓取的出网必须收敛到 network_policy")


def test_the_dial_seam_is_the_only_place_that_opens_a_connection():
    """`network_policy` 里真正拨号的地方只有 `_open` 这一处。"""
    tree = ast.parse(POLICY.read_text(encoding="utf-8"))
    opens = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "open"):
            opens.append((node.lineno, ast.unparse(node.func)))
    assert len(opens) == 1, f"network_policy 里出现 {len(opens)} 处 .open(：{opens}"
    lineno, receiver = opens[0]
    assert receiver == "opener.open", f"唯一的 .open( 不是那个拨号口：{receiver!r}"
    source = POLICY.read_text(encoding="utf-8").splitlines()[lineno - 1]
    assert "opener.open" in source, f"第 {lineno} 行不是那个唯一拨号口：{source!r}"


def test_pet_top_level_does_not_grow_new_dial_sites():
    """`pet/` 顶层也是产品代码：新增"自己造 opener 拨号"的模块必须当场红。

    基线只有 `pet/updater.py`（更新器与素材包下载的逐跳校验出口，独立于聊天联网
    工具）。它只许变少；而且**为什么这条豁免躲不开**由
    `_TOP_LEVEL_DIAL_EXEMPTIONS` 逐条写明（2026-10-31 第四波判定：不能并入
    `network_policy` 的缝，理由与下一版处置见 `docs/BACKLOG.md`）。
    """
    seen = {}
    for path in sorted(PET.glob("*.py")):
        sites = _dial_sites(path)
        if sites:
            seen[path.relative_to(REPO).as_posix()] = len(sites)
    assert seen == _TOP_LEVEL_DIAL_BASELINE, (
        "pet/ 顶层的出网点变了（新增就是绕过了可拦截的缝）："
        f"实测 {seen}，基线 {_TOP_LEVEL_DIAL_BASELINE}")


def test_every_dial_exemption_says_why_it_cannot_use_the_policy_seam():
    """基线里的每条豁免都要写明"为什么不能并入 `network_policy` 的缝"。

    只写"只许变少"是不够的：那样下一次改动只看到"有条豁免"，看不到"删掉它会丢哪一条
    保护"，于是要么不敢动、要么拍脑袋并入。这里要求理由**点名具体语义**（不是"比较复杂"），
    并且键集合与基线双向相等——基线变少时理由必须一起删，否则就是在留死账。
    """
    baseline = set(_TOP_LEVEL_DIAL_BASELINE)
    stated = set(_TOP_LEVEL_DIAL_EXEMPTIONS)
    assert stated == baseline, (
        "豁免理由与基线不一致："
        f"基线有而没写理由的 {sorted(baseline - stated)}，"
        f"写了理由却不在基线的 {sorted(stated - baseline)}")
    problems = []
    for name, item in _TOP_LEVEL_DIAL_EXEMPTIONS.items():
        why = str(item.get("why") or "").strip()
        if len(why) < 200:
            problems.append(f"{name}: 理由太短（{len(why)} 字符），要点名到具体保护而不是一句概括")
        if "network_policy" not in why:
            problems.append(f"{name}: 理由里没有点名它绕开的是哪一条缝（network_policy）")
        if not str(item.get("backlog") or "").strip():
            problems.append(f"{name}: 没有指向 docs/BACKLOG.md 的下一版处置")
    assert not problems, "豁免理由不合规：\n  - " + "\n  - ".join(problems)


def _backlog_sections() -> list[tuple[str, str]]:
    """`docs/BACKLOG.md` 的 `^## ` 小节（标题, 正文）。"""
    text = BACKLOG.read_text(encoding="utf-8")
    sections: list[tuple[str, str]] = []
    title = ""
    body: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if title:
                sections.append((title, "\n".join(body)))
            title, body = line[3:].strip(), []
        elif title:
            body.append(line)
    if title:
        sections.append((title, "\n".join(body)))
    return sections


def test_every_dial_exemption_reason_is_checkable_in_the_tree():
    """理由不是散文：每条结论都要在当前树里有锚点，下一版处置要真在台账里。

    锚点 `(相对路径, 文件里必须出现的字符)` 是这条豁免的**事实依据**：
    例如"并入会换掉信任锚"必须能指向 `pet/chat/providers.py` 里的 `certifi.where()`，
    "无 chat 变体里 `pet.chat` 被排除"必须能指向构建脚本里的排除参数。任何一条锚点消失
    （有人把 `_TrustedRedirect` 删了、把排除参数撤了）都会让这条豁免当场变成待重新判断，
    而不是继续靠一句注释活着。
    """
    assert _TOP_LEVEL_DIAL_EXEMPTIONS, "基线有豁免却一条理由都没写"
    problems: list[str] = []
    for name, item in _TOP_LEVEL_DIAL_EXEMPTIONS.items():
        anchors = item.get("anchors") or ()
        if not anchors:
            problems.append(f"{name}: 没有锚点，理由无法复核")
        tokens = {str(anchor[1]) for anchor in anchors
                  if isinstance(anchor, (tuple, list)) and len(anchor) >= 2}
        missing = [token for token in _REQUIRED_ANCHOR_TOKENS.get(name, ())
                   if token not in tokens]
        if missing:
            problems.append(f"{name}: 结构性依据的锚点不见了 {missing}"
                            "（依据变了就重新判断这条豁免，不要只删锚点）")
        for anchor in anchors:
            try:
                relpath, needle = anchor
            except (TypeError, ValueError):
                problems.append(f"{name}: 锚点 {anchor!r} 不是 (路径, 字串)")
                continue
            path = REPO / relpath
            if not path.is_file():
                problems.append(f"{name}: 锚点文件不存在 {relpath}")
                continue
            if needle not in path.read_text(encoding="utf-8"):
                problems.append(f"{name}: 锚点失配 —— {relpath} 里已经没有 {needle!r}"
                                "（依据变了就必须重新判断这条豁免）")
        needle = str(item.get("backlog") or "").strip()
        if needle and not any(needle in title or needle in body
                              for title, body in _backlog_sections()):
            problems.append(f"{name}: docs/BACKLOG.md 里没有写着 {needle!r} 的下一版处置小节")
    assert not problems, "豁免理由复核不过：\n  - " + "\n  - ".join(problems)


# ---------------------------------------------------------------- 环境：抹平本机代理

@pytest.fixture(autouse=True)
def _no_ambient_system_proxy(monkeypatch):
    """把「本机开没开代理」从用例前提里剔掉：本文件一律按**无代理直连**跑。

    代理是开发机的状态，不是产品行为：``network_policy.proxy_for`` 读的是
    ``urllib.request.getproxies()``，而它在 Windows 上除了环境变量还会读注册表
    （Clash 一类客户端把系统代理写在那里），所以「清掉 ``http_proxy`` 等环境变量」
    并不够——实测清空后 ``getproxies()`` 仍返回 ``127.0.0.1:7890``。本机是否开代理
    会改变 ``pin=True`` 路径的分支：有代理时它在到达被替换的解析缝/拨号缝**之前**
    就以 ``web_proxy_unsupported`` 拒绝，用例守的「两个缝都替换掉之后零 socket」
    根本没被走到。

    「有系统代理时 pin=True 要拒绝」是另一条真实行为，由
    ``test_pinned_page_read_refuses_the_ambient_system_proxy`` 单独断言——两种环境
    都有覆盖，而不是把代理场景删掉。
    """
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    for name in ("http_proxy", "https_proxy", "all_proxy", "no_proxy",
                 "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)


# ---------------------------------------------------------------- 解析缝

def _fake_resolver(host, port, *args, **kwargs):
    return [(None, None, None, None, ("93.184.216.34", int(port or 443)))]


def test_the_resolver_seam_is_module_level_and_defaults_to_the_system_lookup():
    """默认实现仍是系统解析（产品语义不变），且可整条替换。"""
    assert np.RESOLVER is np._default_resolver, "默认值必须还是系统解析器"
    assert callable(np.RESOLVER)

    seen = []

    def resolver(host, port, *args, **kwargs):
        seen.append((str(host), int(port or 0)))
        return _fake_resolver(host, port)

    original = np.RESOLVER
    np.RESOLVER = resolver
    try:
        target = np.check_url("https://www.example.invalid/page")
    finally:
        np.RESOLVER = original
    assert target.addresses == ("93.184.216.34",), target
    assert seen == [("www.example.invalid", 443)], seen


def test_replacing_the_resolver_stops_dns_from_reaching_the_socket(monkeypatch):
    """替换解析缝之后，`check_url` 不许再碰真实的 `socket.getaddrinfo`。"""

    def boom(*args, **kwargs):
        raise AssertionError("解析缝被替换后仍然做了真实 DNS 解析")

    monkeypatch.setattr(np, "RESOLVER", _fake_resolver)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    target = np.check_url("https://www.example.invalid/page")
    assert target.host == "www.example.invalid"


# ---------------------------------------------------------------- 拨号缝

class _FakeResponse:
    status = 200

    def __init__(self, body: bytes, content_type: str = "text/html; charset=utf-8"):
        self._body = body
        self._offset = 0
        self.headers = {"Content-Type": content_type}

    def read(self, amount=None):
        if amount is None:
            chunk = self._body[self._offset:]
        else:
            chunk = self._body[self._offset:self._offset + int(amount)]
        self._offset += len(chunk)
        return chunk

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return None

    def close(self):
        return None


def test_fetch_never_reaches_the_socket_when_both_seams_are_replaced(monkeypatch):
    """A 层要的性质：替换解析缝 + 拨号缝之后，网页读取全程零 socket。"""
    from pet.chat import web_search as ws

    dialed = []

    def fake_open(opener, request, timeout=None, **kwargs):
        dialed.append(getattr(request, "full_url", str(request)))
        return _FakeResponse(b"<html><body>SEAM-BODY-42</body></html>")

    def boom(*args, **kwargs):
        raise AssertionError("两个缝都被替换了，真实网络不该被使用")

    monkeypatch.setattr(np, "RESOLVER", _fake_resolver)
    monkeypatch.setattr(np, "_open", fake_open)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(socket, "create_connection", boom)

    text = ws.fetch_page_text("https://www.example.invalid/page")
    assert "SEAM-BODY-42" in text, text
    assert dialed == ["https://www.example.invalid/page"], dialed


def test_search_api_post_dials_through_the_same_seam(monkeypatch):
    """搜索 API 的付费 POST 也是"出网"：必须走同一个拨号缝，不许自己 urlopen。"""
    from pet.chat import web_search as ws

    methods = []

    def fake_open(opener, request, timeout=None, **kwargs):
        methods.append(getattr(request, "get_method", lambda: "?")())
        return _FakeResponse(b'{"data": {"webPages": {"value": []}}}',
                             content_type="application/json")

    def boom(*args, **kwargs):
        raise AssertionError("搜索 API 的 POST 又自己 urlopen 了")

    monkeypatch.setattr(np, "_open", fake_open)
    monkeypatch.setattr(np, "check_url",
                        lambda url, **kwargs: np.Target("https", "api.example.invalid",
                                                        443, str(url), ("93.184.216.34",)))
    monkeypatch.setattr(ws.urllib.request, "urlopen", boom)

    data = ws._http_post_json("https://api.example.invalid/v1/web-search",
                              {"query": "预算"}, {"Authorization": "Bearer x"},
                              timeout=5.0, verify_ssl=True)
    assert data == {"data": {"webPages": {"value": []}}}, data
    assert methods == ["POST"], methods


def test_the_post_path_keeps_the_system_proxy_and_redirect_semantics(monkeypatch):
    """收敛出网口不许把既有代理语义搞丢：POST 的 opener 仍挂系统代理、仍跟随重定向。"""
    import urllib.request

    monkeypatch.setattr(urllib.request, "getproxies",
                        lambda: {"http": "http://proxy.invalid:3128"})
    opener = np.build_opener(verify_ssl=True, redirects=True)
    kinds = {type(handler).__name__ for handler in opener.handlers}
    assert "HTTPRedirectHandler" in kinds, kinds
    proxied = [handler for handler in opener.handlers
               if type(handler).__name__ == "ProxyHandler" and getattr(handler, "proxies", None)]
    assert proxied, f"POST 路径丢了系统代理：{kinds}"
    # 逐跳校验的 GET 路径保持原样：不装 HTTPRedirectHandler，换成自己的 _NoRedirect
    pinned = np.build_opener(verify_ssl=True, pin=("93.184.216.34",))
    assert "_NoRedirect" in {type(handler).__name__ for handler in pinned.handlers}
