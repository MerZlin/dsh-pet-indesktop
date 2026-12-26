# -*- coding: utf-8 -*-
"""宿主协助进程：把产品**已经有的**抓取式搜索交给 Harness（W11-WEBBRIDGE）。

`H0-SOL-RULING-2026-11-16.md` ③ 的落地形态：默认引擎仍是 `baidu`（免 Key、国内直连），
`enabled` 出厂仍是 `False`——**不替用户打开搜索**。用户打开之后，Harness 侧不再拒这条
路径，而是经本模块回到产品里**同一份**实现（`pet/chat/web_search.py`）：同一个用户、同一个
产品，"这个窗口能搜、那个窗口不能"不再成立。补这条桥**不新增外发对象类别**：还是用户自己
选的引擎、还是同一份 `_run_engine`、还是一次单次查询。

四条边界（每一条都是它容易走歪的方向）：

* **只服务抓取式引擎。** `HARNESS_WEB_SEARCH_HOST_ENGINES` 是 `baidu`/`bing`/`duckduckgo`
  三个免 Key 引擎；`tavily`/`bocha`/`deepseek` 由 Rust 原生实现（本模块一个字节都不碰它们，
  声明里也不会出现 `via:"host"`）。这是"多后端里的可选后端"，不是替换。`searxng` 属另一类：
  Rust 侧也认它，但产品这一代给不出实例地址（自托管），所以**不提供**——裁决与理由在
  `harness_session.HARNESS_WEB_SEARCH_UNAVAILABLE`，别在这里再写一遍。
* **失败分类不合并。** `results` / `empty` / `blocked`（验证码或安全验证）/`parse_error`
  （页面改版，或整页结构不认识）/`network_error` 是五个不同的事实。"页面改版后解析出 0 条"
  如果报成 `empty`，模型会以为"网上没有这件事"——这正是抓取式检索最坏的失效形态。
  **`empty` 需要页面自己给出空态证据**（页面写明"没有找到…"）；一个已知容器都没认出来、
  又没有任何空态证据的页，报 `parse_error`（结构不认识），不报 `empty`。
* **实际用的引擎要说出来。** 免 Key 引擎之间有一条既有兜底链（`web_search._FREE_FALLBACK`）。
  换引擎不是重试，所以 `engineUsed`/`fallbackFrom`/`attempts` 必须把这次换掉的事实带出去，
  不偷偷改变搜索外发对象。
* **不起第二套网络栈、不新增解析器。** 本模块只有薄封装：调用 `web_search.search_one_engine`
  与 `web_search.result_candidates`，把异常翻成类型化 outcome。

为什么**不**把 `web.fetch` 也接到这条桥上：Rust 侧的 `web.fetch`（reqwest + 编码识别 +
offset 分页）今天就能读页面，再声明一条宿主实现只会让两套读取并存、行为分叉——那是"让
既有后端退化"，口径 ① 不允许。所以本服务今天只服务搜索；将来文档 worker 那条链要读页面
时，读的是同一份 `web_search.fetch_page_text`，不是这里。

协议（一行一条 JSON，`--request <json>` 或 stdin）：

```text
请求 {"version":1,"requestId":"…","operation":"search","query":"…",
      "engine":"baidu","limit":5,"allowFallback":true}
回答 {"version":1,"requestId":"…","operation":"search","ok":true,
      "outcome":"results","engine":"baidu","engineUsed":"baidu","fallbackFrom":null,
      "results":[{"title":"…","url":"…","snippet":"…"}],
      "attempts":[{"engine":"baidu","outcome":"results","reason":""}],
      "elapsedMs":123,"reason":""}
```
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

#: 冻结包里 exe 自己就是解释器：内部子命令（`packaging/pet_entry.py` 与
#: `pet/__main__.py` 都要在 `import pet.app` 之前分流它）。
HOST_SERVICE_ARG = "--host-service"
#: 源码态跑本文件时的形态（`python pet/assistant/host_services.py --serve-stdio`）。
SERVE_STDIO_ARG = "--serve-stdio"
#: 一次请求一个参数：不经过 stdin，宿主侧就不必为"写端什么时候关"编一个时序。
REQUEST_ARG = "--request"

PROTOCOL_VERSION = 1

#: 宿主桥能服务的引擎：产品里那三个**抓取结果页**实现的免 Key 引擎。
#: 顺序与 `pet/chat/models.WEB_SEARCH_ENGINES` 的既有顺序一致（`baidu` 仍排第一）。
HARNESS_WEB_SEARCH_HOST_ENGINES = ("baidu", "bing", "duckduckgo")

#: 一次搜索的期限。Rust 侧工具的期限是 30 s（`WEB_SEARCH_TIMEOUT_MS`），这里留足余量给
#: 子进程启动（源码态 Python 冷启约 0.2–0.5 s），又不会让"引擎不答"拖满工具的期限。
HOST_SEARCH_TIMEOUT_MS = 20_000
DEFAULT_SEARCH_TIMEOUT_S = 15.0

OUTCOME_RESULTS = "results"
OUTCOME_EMPTY = "empty"
OUTCOME_BLOCKED = "blocked"
OUTCOME_PARSE_ERROR = "parse_error"
OUTCOME_NETWORK_ERROR = "network_error"
OUTCOME_INVALID_REQUEST = "invalid_request"

#: 抓取式的成绩结果：有结果与"确实没有"都算**调用成功**（`ok=True`）；其余三个是失败。
_SUCCEEDED_OUTCOMES = (OUTCOME_RESULTS, OUTCOME_EMPTY)


class HostServiceUnavailable(RuntimeError):
    """这套部署里起不了宿主协助进程（没有解释器 / 冻结入口没登记这条子命令）。"""


def helper_argv() -> list[str]:
    """交给 Harness 的那条命令（声明里的 `hostCommand`）。

    两种形态：源码态是"本产品的解释器 + 本文件"；冻结态是"exe 自己 + 内部子命令"
    （`packaging/pet_entry.py` 在 `import pet.app` 之前分流，否则会拉起一只桌宠）。

    起不来就**抛**而不是返回一条跑不通的命令：一条每次调用都失败的命令等于给模型一个
    假能力（声明不许比事实说得更满）。
    """
    executable = str(sys.executable or "").strip()
    if not executable:
        raise HostServiceUnavailable(
            "这个进程里没有可用的解释器路径（sys.executable 为空），起不了宿主协助进程")
    if getattr(sys, "frozen", False):
        return [executable, HOST_SERVICE_ARG]
    script = Path(__file__).resolve()
    if not script.is_file():
        raise HostServiceUnavailable(f"宿主协助进程的入口文件不在磁盘上：{script}")
    return [executable, str(script), SERVE_STDIO_ARG]


class _EngineSettings:
    """`web_search` 认识的 settings 形状（只读三项：引擎、条数、Key）。

    抓取式引擎不需要 Key；`resolve_api_key` 仍然存在，因为 `web_search` 的 API 分支会问
    它——返回空串（不是抛异常）就够了，本模块不会把请求路由到 API 分支。
    """

    def __init__(self, engine: str, limit: int):
        self.engine = engine
        self.max_results = limit
        self.api_key = ""

    def resolve_api_key(self) -> str:
        return ""


def _reply(request_id, operation, *, ok, outcome, engine, reason="", **extra) -> dict:
    reply = {
        "version": PROTOCOL_VERSION,
        "requestId": request_id,
        "operation": operation,
        "ok": bool(ok),
        "outcome": outcome,
        "engine": engine,
        "engineUsed": extra.pop("engineUsed", None),
        "fallbackFrom": extra.pop("fallbackFrom", None),
        "results": extra.pop("results", []),
        "attempts": extra.pop("attempts", []),
        "elapsedMs": extra.pop("elapsedMs", 0),
        "reason": str(reason or ""),
    }
    reply.update(extra)
    return reply


def _classify_error(message: str) -> str:
    """一条 `WebSearchError` 的话 → 一个类型。

    人机验证单独成一类：它不是"网络不通"，而是"这个来源今天不给我读"，用户能做的动作
    不同（换引擎 / 稍后再试），所以不许和网络错误合并。
    """
    text = str(message or "")
    if "人机验证" in text or "安全验证" in text:
        return OUTCOME_BLOCKED
    return OUTCOME_NETWORK_ERROR


def _attempt(engine, query, limit, timeout, settings, retry_meta) -> tuple[dict, list[dict]]:
    """跑一个引擎一次，返回（这次尝试的事实，结果行）。

    "解析出 0 条"要说成**三件不同的事**，判据全部来自页面自己的性质
    （`web_search._note_page` 记的四格），而不是"解析器没读出来"这一件：

    * 容器数 > 0、解析器一条也没读出来 ⇒ `parse_error`：页面在、容器在、节点变了；
    * 容器数 == 0、但**页面自己写明没有结果**（`emptyState` 命中）⇒ `empty`：这是明确的
      空态，"没有结果"是页面说的，不是我们猜的；
    * 容器数 == 0、也没有任何空态证据 ⇒ `parse_error`（**结构不认识**）：改版换了容器名、
      或整页交给客户端渲染，都会得到 0 个容器。这条以前报 `empty`，等于把"我读不出来"
      说成"网上没有这件事"（FEIYU §16.8）。
    """
    from pet.chat import web_search

    parse_meta: dict = {}
    try:
        results = web_search.search_one_engine(
            engine, query, limit, settings, timeout=timeout, verify_ssl=True,
            retry_meta=retry_meta, parse_meta=parse_meta)
    except Exception as exc:  # noqa: BLE001 - 任何失败都要变成一个有类型的事实
        reason = str(exc) or f"{type(exc).__name__}"
        return ({"engine": engine, "outcome": _classify_error(reason), "reason": reason}, [])
    rows = [
        {"title": str(item.title or ""), "url": str(item.url or ""),
         "snippet": str(item.snippet or "")}
        for item in results
    ]
    if rows:
        return ({"engine": engine, "outcome": OUTCOME_RESULTS, "reason": ""}, rows)
    candidates = int(parse_meta.get("candidates") or 0)
    if candidates > 0:
        return ({
            "engine": engine,
            "outcome": OUTCOME_PARSE_ERROR,
            "reason": (
                f"引擎「{engine}」的结果页上有 {candidates} 个结果容器，但解析器一条也没读出来——"
                f"这是页面改版（或该引擎换了渲染方式），不是你搜的东西不存在。"
                f"可以换一个引擎再试，或改用网页读取直接打开已知地址。"),
        }, [])
    evidence = str(parse_meta.get("emptyState") or "")
    if evidence:
        return ({
            "engine": engine,
            "outcome": OUTCOME_EMPTY,
            "reason": (
                f"引擎「{engine}」的结果页自己写明没有结果（命中空态标志「{evidence}」），"
                f"这是明确的空态，不是你搜的东西不存在。"),
        }, [])
    hint = str(parse_meta.get("resultsHint") or "")
    said_something = (
        f"页面上还写着「{hint}」，也就是说它自己认为有结果，"
        if hint else "页面上也没有任何“有结果 / 没有结果”的字样，")
    return ({
        "engine": engine,
        "outcome": OUTCOME_PARSE_ERROR,
        "reason": (
            f"引擎「{engine}」的结果页上一个已知的结果容器都没认出来（0 个），{said_something}"
            f"所以这是页面结构不认识（改版或换了渲染方式），不能据此说网上没有这件事。"
            f"可以换一个引擎再试，或改用网页读取直接打开已知地址。"),
    }, [])


def search(query: str, engine: str, *, limit: int = 5, timeout: float = DEFAULT_SEARCH_TIMEOUT_S,
           allow_fallback: bool = True) -> dict:
    """一次宿主侧搜索，返回**类型化**的答复（不抛异常，除了参数本身不合法）。

    为什么逐引擎跑而不是直接调 `web_search.search()`：那个入口把两个引擎的失败拼成
    一句话（`"{first}；备用引擎也失败：{second}"`），失败**类型**在中间就丢了；而这一层
    的整条判据就是"失败类型不许合并"。`search_one_engine` 与 `search()` 兜底链内部调的
    是同一个 `_run_engine`，没有第二份实现。
    """
    from pet.chat import web_search

    started = time.monotonic()
    engine = str(engine or "").strip().lower()
    query = " ".join(str(query or "").split())
    if engine not in HARNESS_WEB_SEARCH_HOST_ENGINES:
        return _reply(None, "search", ok=False, outcome=OUTCOME_INVALID_REQUEST, engine=engine,
                      reason=(f"宿主桥不服务引擎「{engine}」：它只服务抓取式引擎 "
                              f"{' / '.join(HARNESS_WEB_SEARCH_HOST_ENGINES)}。"
                              f"带 Key 的 JSON 后端由 Harness 自己直接调用。"))
    if not query:
        return _reply(None, "search", ok=False, outcome=OUTCOME_INVALID_REQUEST, engine=engine,
                      reason="搜索词为空")
    limit = max(1, min(10, int(limit or 5)))
    settings = _EngineSettings(engine, limit)
    retry_meta: dict = {"calls": []}

    chain = [engine]
    if allow_fallback and engine in web_search._FREE_FALLBACK:
        chain.append(web_search._FREE_FALLBACK[engine])

    attempts: list[dict] = []
    rows: list[dict] = []
    used = None
    for candidate in chain:
        attempt, rows = _attempt(candidate, query, limit, timeout, settings, retry_meta)
        attempts.append(attempt)
        if attempt["outcome"] in _SUCCEEDED_OUTCOMES:
            used = candidate
            break
    elapsed_ms = int((time.monotonic() - started) * 1000)

    primary = attempts[0]
    rows = rows[:limit]
    if rows:
        used = attempts[-1]["engine"]
        note = ""
        if used != engine:
            note = (f"引擎「{engine}」这次没给出结果（{primary['outcome']}），"
                    f"结果来自产品里的备用引擎「{used}」；两个引擎都记在 attempts 里。")
        return _reply(None, "search", ok=True, outcome=OUTCOME_RESULTS, engine=engine,
                      engineUsed=used, fallbackFrom=engine if used != engine else None,
                      results=rows, attempts=attempts, elapsedMs=elapsed_ms, reason=note)
    # 没有结果行。主引擎（用户选的那个）如果是"被挡住 / 页面改版 / 结构不认识 / 网络不通"，
    # 报的就是**那一件事**——哪怕备用引擎说了"我这边没有结果"。把备用引擎的 empty 顶上去，
    # 等于把"你的引擎页面改版了"说成"网上没有这件事"，这是本层唯一不许犯的错。
    if primary["outcome"] != OUTCOME_EMPTY:
        reason = primary["reason"]
        if len(attempts) > 1:
            reason = (f"{reason}；备用引擎「{attempts[1]['engine']}」也没给出结果："
                      f"{attempts[1]['reason'] or attempts[1]['outcome']}")
        return _reply(None, "search", ok=False, outcome=primary["outcome"], engine=engine,
                      reason=reason, attempts=attempts, elapsedMs=elapsed_ms)
    # 走到这里说明主引擎给的是**明确空态**（`_attempt` 只让"页面自己写明没有结果"落 empty），
    # 所以那句人话引的是页面自己给的证据，而不是"页面大概正常"这种我们没资格说的话。
    return _reply(
        None, "search", ok=True, outcome=OUTCOME_EMPTY, engine=engine, engineUsed=engine,
        results=[], attempts=attempts, elapsedMs=elapsed_ms,
        reason=primary["reason"] or f"引擎「{engine}」的页面明确说没有结果")


def handle_request(request) -> dict:
    """一条请求 → 一条答复。形状不认识就是**类型化的拒绝**，不猜、不默认补值。"""
    if not isinstance(request, dict):
        return _reply(None, "", ok=False, outcome=OUTCOME_INVALID_REQUEST, engine="",
                      reason="请求必须是一个 JSON 对象")
    request_id = request.get("requestId")
    operation = str(request.get("operation") or "").strip()
    version = request.get("version", PROTOCOL_VERSION)
    if version != PROTOCOL_VERSION:
        return _reply(request_id, operation, ok=False, outcome=OUTCOME_INVALID_REQUEST,
                      engine="", reason=f"不认识的协议版本 {version!r}")
    if operation != "search":
        return _reply(request_id, operation, ok=False, outcome=OUTCOME_INVALID_REQUEST,
                      engine="", reason="宿主桥今天只服务 operation=search")
    try:
        limit = int(request.get("limit") or 5)
        timeout_ms = int(request.get("timeoutMs") or HOST_SEARCH_TIMEOUT_MS)
    except (TypeError, ValueError):
        return _reply(request_id, operation, ok=False, outcome=OUTCOME_INVALID_REQUEST,
                      engine="", reason="limit / timeoutMs 必须是整数")
    reply = search(
        str(request.get("query") or ""), str(request.get("engine") or ""),
        limit=limit, timeout=max(1.0, min(60.0, timeout_ms / 1000.0)),
        allow_fallback=bool(request.get("allowFallback", False)),
    )
    reply["requestId"] = request_id
    return reply


def _reply_for_line(line: str) -> dict:
    text = str(line or "").strip()
    if not text:
        return _reply(None, "", ok=False, outcome=OUTCOME_INVALID_REQUEST, engine="",
                      reason="空请求")
    try:
        request = json.loads(text)
    except ValueError as exc:
        return _reply(None, "", ok=False, outcome=OUTCOME_INVALID_REQUEST, engine="",
                      reason=f"请求不是 JSON（{exc}）")
    return handle_request(request)


def _emit(sink, reply: dict) -> None:
    """把一条答复写到 `sink` 上，**字节恒为 UTF-8**。

    不能只 `sink.write(json.dumps(..., ensure_ascii=False))`：`sys.stdout` 用控制台/环境
    编码（Windows 上可能是 cp936），而读这一端按 UTF-8 解 JSON——中文标题会在半路变成替换
    字符，看起来像"引擎给了乱码"。所以直接写编码后的字节；`StringIO`（测试）没有
    `.buffer` 时按字符写。
    """
    line = json.dumps(reply, ensure_ascii=False) + "\n"
    buffer = getattr(sink, "buffer", None)
    if buffer is not None:
        buffer.write(line.encode("utf-8"))
        buffer.flush()
    else:
        sink.write(line)
        sink.flush()


def serve_stdio(stream_in=None, stream_out=None) -> int:
    """一行一条请求、一行一条答复。诊断走 stderr，stdout 只放答复。"""
    source = stream_in if stream_in is not None else sys.stdin
    sink = stream_out if stream_out is not None else sys.stdout
    for line in source:
        if not str(line).strip():
            continue
        _emit(sink, _reply_for_line(line))
    return 0


def main(argv=None) -> int:
    """进程入口：`--request <json>` 一次一条，或 `--serve-stdio` 连续多条。"""
    args = list(sys.argv[1:] if argv is None else argv)
    for ignore in (HOST_SERVICE_ARG, SERVE_STDIO_ARG):
        while ignore in args:
            args.remove(ignore)
    if REQUEST_ARG in args:
        index = args.index(REQUEST_ARG)
        payload = args[index + 1] if index + 1 < len(args) else ""
        _emit(sys.stdout, _reply_for_line(payload))
        return 0
    return serve_stdio()


if __name__ == "__main__":  # pragma: no cover - 进程入口
    # 直接按文件跑时（源码态宿主桥就是这么起的）没有包的上下文：把仓库根放进
    # sys.path 再以 `pet.assistant.host_services` 的身份进来，相对导入才成立。
    _root = Path(__file__).resolve().parents[2]
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    from pet.assistant.host_services import main as _main

    raise SystemExit(_main())
