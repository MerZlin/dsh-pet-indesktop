"""联网搜索：搜索引擎适配 + 网页正文抓取（纯 urllib，无第三方依赖）。

DeepSeek 等 OpenAI 兼容 API 本身不带联网能力，providers.py 在正式回答前
先让模型（非思考模式、工具调用）决定要不要搜、搜什么，由本模块执行搜索/读网页，
再把结果作为上下文交给正式回答。

引擎：
- baidu：免 Key，抓取百度网页结果（默认；国内直连可用）
- duckduckgo：免 Key，抓取 html.duckduckgo.com（国内网络通常需要代理）
- bing：免 Key，抓取 www.bing.com 网页结果（2026-10-21 起；服务端仍直接吐结果
  节点，见 `parse_bing_html`）
  三个免 Key 引擎互为兜底；频繁请求会被要求人机验证，此时如实报错，不尝试绕过。
- bocha：博查 Web Search API（需 Key，国内可用）
- tavily：Tavily Search API（需 Key）

**Google 不在这里**：2026-10-21 本机实测 `www.google.com/search` 返回的是纯 JS
外壳（92 KB 页面里 `<h3>` 0 个、`/url?q=` 0 个、命中 `/httpservice/retry/enablejs`），
服务端不再下发可解析的结果节点，正则抓取只能抓到脚本；要支持就得内置 JS 引擎/浏览器，
与"纯 urllib 无第三方依赖"的定位冲突。等 Google 恢复服务端渲染再加，别绕过。
"""
from __future__ import annotations

import html as _html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from . import network_policy as np
from . import tool_execution as tx
from .providers import build_browser_headers

ENGINE_LABELS = {
    'baidu': '百度（免 Key）',
    'duckduckgo': 'DuckDuckGo（免 Key）',
    'bing': 'Bing（免 Key）',
    'bocha': '博查 Bocha（需 API Key）',
    'tavily': 'Tavily（需 API Key）',
    # W10：DeepSeek 的搜索接口（JSON API，按次计费 ¥5/千次）。与上面五个**并列**，
    # 不替换任何一个；选它才用它。
    'deepseek': 'DeepSeek 搜索（使用现有服务商密钥）',
}

#: DeepSeek 搜索端点（与 `pet/assistant/harness_session.py` 的声明同源）。
DEEPSEEK_SEARCH_ENDPOINT = 'https://api.deepseek.com/v1/tools/search'
#: 低于这个 rerank 分数视为**没有相关结果**。实测：随机串查询也回 10 条，分数 0.05–0.11；
#: 正常查询 2.21–2.97。用「返回空数组」判空会把 10 条垃圾当 10 条答案。
DEEPSEEK_MIN_RERANK = 0.5

_HTML_ACCEPT = 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
_MAX_PAGE_BYTES = 2 * 1024 * 1024


class WebSearchError(RuntimeError):
    pass


@dataclass
class SearchResult:
    title: str
    url: str
    snippet: str = ''


def _clean_text(fragment: str) -> str:
    fragment = re.sub(r'<(script|style|noscript|svg)\b.*?</\1\s*>', ' ', fragment, flags=re.S | re.I)
    fragment = re.sub(r'<[^>]+>', ' ', fragment)
    return ' '.join(_html.unescape(fragment).split())


def _note_call(retry_meta: dict | None, *, ok: bool, report, error: str = '') -> None:
    """把**这一次**网络调用记进台账（供 :func:`summarize_retry_meta` 汇总）。

    只记次数与原因码：没有 URL、没有正文、没有响应头。主备引擎切换与同一请求的重试
    都靠这份逐次记录分开。
    """
    if retry_meta is None:
        return
    entry = {'ok': bool(ok), 'attempts': 1, 'reasons': [], 'error': str(error or '')}
    if report is not None:
        entry['attempts'] = max(1, int(getattr(report, 'attempts', 1) or 1))
        entry['reasons'] = [str(item) for item in (getattr(report, 'reasons', ()) or ())]
        entry['stopped'] = bool(getattr(report, 'stopped', False))
        if getattr(report, 'stop_reason', ''):
            entry['stop_reason'] = str(report.stop_reason)
    retry_meta.setdefault('calls', []).append(entry)


def summarize_retry_meta(retry_meta: dict | None) -> dict:
    """把逐次台账汇总成一份**同口径**的事实：总次数、原因、引擎序列、是否换过引擎。

    "换引擎"（fallback）与"同一个请求的重试"是两件事：前者是免费引擎之间兜底，
    后者是同一个请求的重试；汇总里两者分开表达，界面上不会把"换了引擎"说成"重试"。
    """
    empty = {'attempts': 0, 'reasons': (), 'engines': (), 'fallback': False,
             'stopped': False, 'note': '', 'errors': ()}
    if not isinstance(retry_meta, dict):
        return empty
    calls = [item for item in (retry_meta.get('calls') or []) if isinstance(item, dict)]
    if not calls:
        return empty
    attempts = 0
    reasons: list = []
    engines: list = []
    errors: list = []
    stopped = False
    for call in calls:
        attempts += max(1, int(call.get('attempts', 1) or 1))
        for reason in call.get('reasons') or ():
            text = str(reason)
            if text not in reasons:
                reasons.append(text)
        engine = str(call.get('engine') or '')
        if engine and engine not in engines:
            engines.append(engine)
        if call.get('error') and str(call['error']) not in errors:
            errors.append(str(call['error']))
        if call.get('stopped'):
            stopped = True
    fallback = len(engines) > 1
    labels = {'transport': '传输失败', 'http_429': 'HTTP 429', 'http_503': 'HTTP 503'}
    detail = '、'.join(labels.get(reason, reason) for reason in reasons)
    parts: list = []
    if fallback:
        parts.append('换了引擎（' + ' → '.join(engines) + '）')
    if attempts > 1:
        parts.append(f'一共试了 {attempts} 次' + (f'：{detail}' if detail else ''))
    elif detail:
        parts.append(detail)
    note = ('（' + '；'.join(parts) + '）') if parts else ''
    return {'attempts': attempts, 'reasons': tuple(reasons), 'engines': tuple(engines),
            'fallback': fallback, 'stopped': stopped, 'note': note,
            'errors': tuple(errors)}


def _http_get(url: str, *, timeout: float, verify_ssl: bool, accept: str = _HTML_ACCEPT,
              max_bytes: int = _MAX_PAGE_BYTES, retry_meta: dict | None = None,
              pin: bool = False):
    """GET 一个网页/搜索页并解码成文本（**唯一的网页读取出口**）。

    K5：真正的拨号交给 :mod:`network_policy`——每次请求前与每次重定向都校验
    scheme/host/port 与 DNS 的全部结果（回环/私网/链路本地/云元数据一律拒绝），
    响应体分块读、每块都查取消与时间预算，只对幂等 GET 的传输失败与 429/503
    做有界重试。`retry_meta` 非空时收下重试台账（次数与原因码，**不含** URL/正文）。

    返回 ``(文本, Content-Type)``：与旧实现逐字相同，`search` / `fetch_page_text`
    的调用点没有第二个分支。
    """
    headers = build_browser_headers({'Accept': accept})
    policy = tx.current_retry_policy()
    try:
        payload, report = np.fetch_with_retry(
            url, timeout=timeout, verify_ssl=verify_ssl, accept=accept,
            max_bytes=max_bytes, headers=headers, policy=policy, pin=pin)
    except np.NetworkPolicyError as exc:
        _note_call(retry_meta, ok=False, report=None, error=exc.code)
        raise WebSearchError(f'这个地址不允许读取：{exc}') from exc
    except tx.ExecutionStop as exc:
        # 取消/超时是**执行状态**，不是"网页读取失败"（注册表按码收口）；
        # 但这一次的台账照样要留下。
        _note_call(retry_meta, ok=False, report=getattr(exc, 'report', None),
                   error=exc.code)
        raise
    except np.FetchFailure as exc:
        _note_call(retry_meta, ok=False, report=getattr(exc, 'report', None),
                   error=exc.code)
        note = str(getattr(exc, 'retry_note', '') or '')
        if exc.kind == 'http':
            raise WebSearchError(f'HTTP {exc.status}{note}') from exc
        raise WebSearchError(f'{exc}{note}') from exc
    except (urllib.error.URLError, OSError) as exc:
        _note_call(retry_meta, ok=False, report=None, error='network_transport')
        raise WebSearchError(f'网络连接失败：{getattr(exc, "reason", exc)}') from exc
    _note_call(retry_meta, ok=True, report=report)
    if retry_meta is not None:
        retry_meta['note'] = retry_meta.get('note', '')
    raw = payload.raw
    charset = ''
    try:
        charset = _charset_of(payload.content_type)
    except Exception:  # noqa: BLE001 - 头畸形就当没写字符集
        charset = ''
    ctype = payload.content_type or ''
    if not charset:
        m = re.search(rb'<meta[^>]+charset=["\']?([\w-]+)', raw[:4096], re.I)
        charset = m.group(1).decode('ascii', 'ignore') if m else 'utf-8'
    try:
        text = raw.decode(charset, 'replace')
    except LookupError:
        text = raw.decode('utf-8', 'replace')
    return text, ctype


def _charset_of(content_type: str) -> str:
    """从 ``Content-Type`` 里取 charset（和旧实现一样只认标准的 ``charset=``）。"""
    match = re.search(r'charset\s*=\s*"?([\w.-]+)', str(content_type or ''), re.I)
    return match.group(1) if match else ''


def _http_post_json(url: str, payload: dict, headers: dict, *, timeout: float,
                    verify_ssl: bool, retry_meta: dict | None = None) -> dict:
    """搜索 API 的 POST：**不重试**（POST 重放可能计费/重复消耗额度）。

    与 GET 共享同一套请求前纪律（K5 返工第 5 条）：
    - 地址校验（scheme/host/port + DNS 全部结果，端点虽固定也不放宽）；
    - **取消/预算检查在拨号之前**：取消之后一个字节都不发；
    - 单次 socket 超时取"配置的 timeout"与"剩余预算"的较小值；
    - 响应体**分块**读，每块之间查取消与预算（大响应不会一个人占住整个回合）。
    """
    hdrs = build_browser_headers({'Content-Type': 'application/json', 'Accept': 'application/json'})
    hdrs.update(headers)
    try:
        np.check_url(url)
    except np.NetworkPolicyError as exc:
        raise WebSearchError(f'这个地址不允许读取：{exc}') from exc
    tx.checkpoint('搜索 API 请求之前')
    remaining = tx.remaining_seconds()
    call_timeout = float(timeout)
    if remaining is not None:
        call_timeout = max(0.1, min(call_timeout, float(remaining)))
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                                 headers=hdrs, method='POST')
    try:
        with np.dial(req, timeout=call_timeout, verify_ssl=verify_ssl, redirects=True) as resp:
            raw = np.read_body(resp, np.MAX_FETCH_BYTES)
            data = json.loads(raw.decode('utf-8', 'replace'))
    except urllib.error.HTTPError as exc:
        _note_call(retry_meta, ok=False, report=None, error=f'http_{exc.code}')
        detail = exc.read(1024).decode('utf-8', 'replace')
        if exc.code in (401, 403):
            raise WebSearchError(f'搜索 API Key 无效或无权限（HTTP {exc.code}）') from exc
        raise WebSearchError(f'HTTP {exc.code}：{" ".join(detail.split())[:200]}') from exc
    except tx.ExecutionStop:
        _note_call(retry_meta, ok=False, report=None, error='cancelled')
        raise
    except (urllib.error.URLError, OSError) as exc:
        _note_call(retry_meta, ok=False, report=None, error='network_transport')
        raise WebSearchError(f'网络连接失败：{getattr(exc, "reason", exc)}') from exc
    except ValueError as exc:
        _note_call(retry_meta, ok=False, report=None, error='bad_json')
        raise WebSearchError('搜索服务返回了无效 JSON') from exc
    _note_call(retry_meta, ok=True, report=None)
    return data


# ------------------------------------------------------------------ 解析器（纯函数，便于测试）

#: 每个抓取式引擎的**结果容器**切分点。解析器与「这次到底有没有解析失败」用的是同一个
#: 正则（W11-WEBBRIDGE）：页面上的容器数 > 0 而解析出 0 条 = 改版，不是"没有结果"。
#: 两份正则各写一遍，改一处漏一处，判断就会退化成"看起来没问题"。
RESULT_MARKERS = {
    'baidu': re.compile(r'(?=<div[^>]*class="result(?:-op)? c-container)'),
    'bing': re.compile(r'<li class="b_algo"'),
    'duckduckgo': re.compile(r'<div class="result results_links'),
}


def result_candidates(engine: str, page: str) -> int:
    """页面上看起来是结果容器的个数（不认识这个引擎就是 0）。"""
    marker = RESULT_MARKERS.get(str(engine or '').strip().lower())
    if marker is None:
        return 0
    return max(0, len(marker.split(str(page or ''))) - 1)


#: 页面**自己写明没有结果**的证据（按引擎）。与 `RESULT_MARKERS` 同一层、同一个用途：
#: 一个是"结果容器长什么样"，一个是"页面自己怎么声明空态"。这里只做子串命中，不抽任何结果，
#: 也不认识新的引擎——空态表认的引擎必须是容器表认的同一批（守卫
#: `tests/test_host_services_bridge.py::test_the_empty_state_markers_are_not_a_second_parser`）。
#:
#: 为什么需要这张表：`result_candidates() == 0` 只说明"解析器没认出容器"，说明不了
#: "网上没有这件事"——改版、客户端渲染、真没有结果，三种情况都会得到 0。把 `empty` 这个结论
#: 压在"页面自己说了没有结果"上面，是"我读不出来"与"真的没有"唯一的区分办法（FEIYU §16.8）。
EMPTY_STATE_MARKERS = {
    'baidu': ('class="nors"', '没有找到与'),
    'bing': ('class="b_no"', 'There are no results'),
    'duckduckgo': ('class="no-results"', 'No results.'),
}

#: 页面**自己声称有结果**的证据。只在"一个已知容器都没认出来"时才用得上：它把
#: "页面说有 12,300 条、我一个容器都没认出来"这句人话说得出口，而不是含糊成"读不出来"。
RESULT_HINTS = {
    'baidu': ('为您找到相关结果', 'class="result-stats"'),
    'bing': ('class="sb_count"',),
    'duckduckgo': ('class="result__count"',),
}


def _first_marker(markers, page: str) -> str:
    """命中的那一条标志（原样返回，便于写进人话；空串 = 一条也没命中）。"""
    text = str(page or '')
    lowered = text.lower()
    for marker in markers or ():
        if marker in text or marker.lower() in lowered:
            return marker
    return ''


def empty_state_evidence(engine: str, page: str) -> str:
    """页面自己写明的空态标志（空串 = 没有这类证据）。"""
    return _first_marker(EMPTY_STATE_MARKERS.get(str(engine or '').strip().lower()), page)


def results_hint_evidence(engine: str, page: str) -> str:
    """页面自己声称"有结果"的标志（空串 = 它没这么说）。"""
    return _first_marker(RESULT_HINTS.get(str(engine or '').strip().lower()), page)


def parse_duckduckgo_html(page: str, limit: int) -> list[SearchResult]:
    results: list[SearchResult] = []
    for chunk in RESULT_MARKERS['duckduckgo'].split(page)[1:]:
        if 'result--ad' in chunk[:300]:
            continue
        m = re.search(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
        if not m:
            continue
        href = _html.unescape(m.group(1))
        if href.startswith('//'):
            href = 'https:' + href
        target = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get('uddg', [href])[0]
        if 'duckduckgo.com/y.js' in target:
            continue
        s = re.search(r'class="result__snippet"[^>]*>(.*?)</a>', chunk, re.S)
        results.append(SearchResult(_clean_text(m.group(2)), target, _clean_text(s.group(1)) if s else ''))
        if len(results) >= limit:
            break
    return results


def parse_baidu_html(page: str, limit: int) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    for chunk in RESULT_MARKERS['baidu'].split(page)[1:]:
        mu = re.search(r'\bmu="([^"]*)"', chunk[:2000])
        h3 = re.search(r'<h3[^>]*>(.*?)</h3>', chunk, re.S)
        if not mu or not h3:
            continue
        url = _html.unescape(mu.group(1)).strip()
        host = urllib.parse.urlparse(url).netloc
        if (not url.startswith('http') or 'nourl' in url or url in seen
                or (host.endswith('baidu.com') and ('/s?' in url or 'recommend' in host))):
            continue
        title = _clean_text(h3.group(1))
        snippet = _clean_text(chunk[h3.end():h3.end() + 8000])
        snippet = re.split(r'"\}|"clamp"|\{"', snippet)[0].strip()[:300]
        if not title:
            continue
        seen.add(url)
        results.append(SearchResult(title, url, snippet))
        if len(results) >= limit:
            break
    return results


def parse_bing_html(page: str, limit: int) -> list[SearchResult]:
    """Bing 网页结果：`<li class="b_algo"><h2><a href=…>标题</a></h2>…<p>摘要</p>`。

    广告在 `b_ad` 块里（不是 `b_algo`），Bing 自跳转链接（`bing.com/aclick`）即使
    混进 `b_algo` 也剔掉——它们对模型没有信息量。
    """
    results: list[SearchResult] = []
    for chunk in RESULT_MARKERS['bing'].split(page)[1:]:
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S)
        if not m:
            continue
        url = _html.unescape(m.group(1)).strip()
        if not url.startswith('http') or 'bing.com/aclick' in url:
            continue
        host = urllib.parse.urlparse(url).netloc
        if host == 'bing.com' or host.endswith('.bing.com') \
                or host == 'microsofttranslator.com' or host.endswith('.microsofttranslator.com'):
            continue
        title = _clean_text(m.group(2))
        if not title:
            continue
        s = re.search(r'<p[^>]*>(.*?)</p>', chunk, re.S)
        snippet = _clean_text(s.group(1))[:300] if s else ''
        results.append(SearchResult(title, url, snippet))
        if len(results) >= limit:
            break
    return results


def html_to_text(page: str) -> str:
    """粗粒度正文提取：去脚本/样式/导航，块级标签转换行。"""
    title_m = re.search(r'<title[^>]*>(.*?)</title>', page, re.S | re.I)
    body = re.sub(r'<(script|style|noscript|svg|nav|footer|header|form|iframe)\b.*?</\1\s*>', ' ', page, flags=re.S | re.I)
    body = re.sub(r'<!--.*?-->', ' ', body, flags=re.S)
    body = re.sub(r'<(br|/p|/div|/li|/h[1-6]|/tr|/section|/article)\b[^>]*>', '\n', body, flags=re.I)
    body = _html.unescape(re.sub(r'<[^>]+>', ' ', body))
    lines = [' '.join(line.split()) for line in body.splitlines()]
    text = '\n'.join(line for line in lines if len(line) > 1)
    title = _clean_text(title_m.group(1)) if title_m else ''
    return (f'标题：{title}\n' if title else '') + text


# ------------------------------------------------------------------ 对外入口

# 免 Key 引擎靠抓网页，频繁请求会被要求人机验证（不会也不应自动绕过）：
# 一个失败时自动换另一个兜底，两个都失败才报错。
_FREE_FALLBACK = {'baidu': 'duckduckgo', 'duckduckgo': 'baidu', 'bing': 'baidu'}
_CAPTCHA_HINT = '，请稍后再试；需要稳定联网可在 AI 设置里改用博查 / Tavily'


def search(query: str, settings, *, timeout: float = 15.0, verify_ssl: bool = True,
           retry_meta: dict | None = None, parse_meta: dict | None = None) -> list[SearchResult]:
    query = ' '.join(str(query or '').split())
    if not query:
        raise WebSearchError('搜索词为空')
    engine = getattr(settings, 'engine', 'baidu')
    limit = max(1, min(10, int(getattr(settings, 'max_results', 5) or 5)))
    if engine not in _FREE_FALLBACK:
        return _run_engine(engine, query, limit, settings, timeout, verify_ssl, retry_meta,
                           parse_meta)
    try:
        return _run_engine(engine, query, limit, settings, timeout, verify_ssl, retry_meta,
                           parse_meta)
    except WebSearchError as first:
        try:
            return _run_engine(_FREE_FALLBACK[engine], query, limit, settings, timeout,
                               verify_ssl, retry_meta, parse_meta)
        except WebSearchError as second:
            raise WebSearchError(f'{first}；备用引擎也失败：{second}') from second


def search_one_engine(engine: str, query: str, limit: int, settings, *, timeout: float = 15.0,
                      verify_ssl: bool = True, retry_meta: dict | None = None,
                      parse_meta: dict | None = None) -> list[SearchResult]:
    """只跑**一个**引擎（`search()` 的兜底链内部调的就是它）。

    存在的理由：宿主桥（`pet/assistant/host_services.py`）必须逐次知道"这一次是哪个引擎、
    为什么失败"，而 `search()` 把两次失败拼成一句话——失败**类型**在中间就丢了，而抓取式
    检索的整条判据就是"被挡住 / 解析失败 / 网络不通 / 真的没有"不许合并。
    """
    engine = str(engine or '').strip().lower()
    query = ' '.join(str(query or '').split())
    if not query:
        raise WebSearchError('搜索词为空')
    limit = max(1, min(10, int(limit or 5)))
    return _run_engine(engine, query, limit, settings, timeout, verify_ssl, retry_meta,
                       parse_meta)


def _note_page(parse_meta, engine, page: str) -> None:
    """把"这一页长什么样"记进 `parse_meta`（只在调用方要的时候记）。

    四格事实，都是**页面自己的性质**，不是解析结论：

    * `candidates`：解析器自己的切分正则数出的结果容器个数（不认识这个引擎就是 0）；
    * `pageBytes`：这一页多大；
    * `emptyState`：页面**自己写明没有结果**的那条标志（空串 = 没有这类证据）；
    * `resultsHint`：页面**自己声称有结果**的那条标志（空串 = 它没这么说）。

    后两格是给"解析出 0 条"分类用的（`pet/assistant/host_services.py::_attempt`）：
    只有 `emptyState` 命中才允许说 `empty`，否则那是"结构不认识"。这两格都是**页面声明**
    的证据，不是第二套解析器——不抽标题、不抽地址、不认识容器表以外的引擎。
    """
    if not isinstance(parse_meta, dict):
        return
    parse_meta['engine'] = str(engine)
    parse_meta['pageBytes'] = len(page)
    parse_meta['candidates'] = result_candidates(engine, page)
    parse_meta['emptyState'] = empty_state_evidence(engine, page)
    parse_meta['resultsHint'] = results_hint_evidence(engine, page)


def _run_engine(engine, query, limit, settings, timeout, verify_ssl, retry_meta=None,
                parse_meta=None):
    """跑一个引擎，并给这一次的网络调用**打上引擎标签**（台账据此区分换引擎 vs 重试）。"""
    before = len(retry_meta.get('calls') or ()) if isinstance(retry_meta, dict) else 0
    try:
        return _search_engine(engine, query, limit, settings, timeout, verify_ssl, retry_meta,
                              parse_meta)
    finally:
        if isinstance(retry_meta, dict):
            for entry in (retry_meta.get('calls') or ())[before:]:
                entry.setdefault('engine', str(engine))


def _search_engine(engine, query, limit, settings, timeout, verify_ssl, retry_meta=None,
                   parse_meta=None) -> list[SearchResult]:
    if engine == 'baidu':
        page, _ = _http_get('https://www.baidu.com/s?ie=utf-8&wd=' + urllib.parse.quote(query), timeout=timeout, verify_ssl=verify_ssl, retry_meta=retry_meta)
        if 'wappass.baidu.com' in page[:5000] or '百度安全验证' in page[:5000]:
            raise WebSearchError('百度要求人机验证' + _CAPTCHA_HINT)
        _note_page(parse_meta, engine, page)
        return parse_baidu_html(page, limit)
    if engine == 'bing':
        page, _ = _http_get('https://www.bing.com/search?q=' + urllib.parse.quote(query) + '&setlang=zh-CN',
                            timeout=timeout, verify_ssl=verify_ssl, retry_meta=retry_meta)
        if 'b_captcha' in page or 'bing.com/challenge' in page[:20000]:
            raise WebSearchError('Bing 要求人机验证' + _CAPTCHA_HINT)
        _note_page(parse_meta, engine, page)
        return parse_bing_html(page, limit)
    if engine in ('bocha', 'tavily', 'deepseek'):
        from .models import resolve_api_key_call

        if hasattr(settings, 'resolve_api_key'):
            key, problem = resolve_api_key_call(settings.resolve_api_key)
        else:
            key, problem = str(getattr(settings, 'api_key', '') or ''), ''
        if problem:
            raise WebSearchError(problem)
        if not key:
            raise WebSearchError(f'{ENGINE_LABELS.get(engine, engine)} 未配置 API Key（AI 设置 → 深度思考与联网）')
        if engine == 'deepseek':
            # 请求形状与响应字段见 `evidence/45/H0-DEEPSEEK-APP-API-PROBE-2026-11-16.md` §2.1。
            data = _http_post_json(DEEPSEEK_SEARCH_ENDPOINT,
                                   {'query': query, 'count': limit, 'need_content': False},
                                   {'Authorization': f'Bearer {key}'}, timeout=timeout,
                                   verify_ssl=verify_ssl, retry_meta=retry_meta)
            results = (data or {}).get('results') if isinstance(data, dict) else None
            if not isinstance(results, list):
                # 形状不对是**故障**，不是「没搜到」：把解析失败说成零结果会让模型
                # 以为"网上没有这件事"。
                raise WebSearchError('DeepSeek 搜索返回的响应里没有 results 数组（接口形状变了？）')
            picked: list[SearchResult] = []
            for item in results:
                if not isinstance(item, dict):
                    continue
                url = str(item.get('url') or '').strip()
                if not url:
                    continue
                try:
                    score = float(item.get('rerank_score'))
                except (TypeError, ValueError):
                    score = None
                if score is not None and score < DEEPSEEK_MIN_RERANK:
                    # 分数低于下限 ⇒ 不是这条问题的答案；丢掉但不算失败。
                    continue
                title = str(item.get('title') or item.get('site_name') or url).strip()
                snippet = str(item.get('summary') or item.get('snippet') or '')[:600]
                picked.append(SearchResult(title, url, snippet))
                if len(picked) >= limit:
                    break
            return picked
        if engine == 'bocha':
            data = _http_post_json('https://api.bochaai.com/v1/web-search',
                                   {'query': query, 'summary': True, 'count': limit, 'freshness': 'noLimit'},
                                   {'Authorization': f'Bearer {key}'}, timeout=timeout,
                                   verify_ssl=verify_ssl, retry_meta=retry_meta)
            pages = (((data or {}).get('data') or {}).get('webPages') or {}).get('value') or []
            return [SearchResult(str(p.get('name', '')), str(p.get('url', '')), str(p.get('summary') or p.get('snippet') or '')[:600])
                    for p in pages[:limit] if isinstance(p, dict)]
        data = _http_post_json('https://api.tavily.com/search',
                               {'query': query, 'max_results': limit, 'search_depth': 'basic'},
                               {'Authorization': f'Bearer {key}'}, timeout=timeout,
                               verify_ssl=verify_ssl, retry_meta=retry_meta)
        return [SearchResult(str(r.get('title', '')), str(r.get('url', '')), str(r.get('content', ''))[:600])
                for r in (data or {}).get('results', [])[:limit] if isinstance(r, dict)]
    page, _ = _http_get('https://html.duckduckgo.com/html/?q=' + urllib.parse.quote(query), timeout=timeout, verify_ssl=verify_ssl, retry_meta=retry_meta)
    if 'anomaly-modal' in page or 'bots use DuckDuckGo too' in page:
        raise WebSearchError('DuckDuckGo 要求人机验证' + _CAPTCHA_HINT)
    _note_page(parse_meta, engine, page)
    return parse_duckduckgo_html(page, limit)


def fetch_page_text(url: str, *, timeout: float = 15.0, verify_ssl: bool = True,
                    max_chars: int = 5000, retry_meta: dict | None = None) -> str:
    url = str(url or '').strip()
    try:
        scheme = urllib.parse.urlparse(url).scheme
    except ValueError:
        scheme = ''
    if scheme not in ('http', 'https'):
        raise WebSearchError('只支持 http/https 网址')
    page, ctype = _http_get(url, timeout=timeout, verify_ssl=verify_ssl,
                            retry_meta=retry_meta, pin=True)
    if ctype and 'html' not in ctype and 'text' not in ctype:
        raise WebSearchError(f'不支持的网页类型：{ctype.split(";")[0]}')
    text = html_to_text(page) if '<' in page[:2000] else page
    return text[:max_chars] + ('…（已截断）' if len(text) > max_chars else '')


def format_results(query: str, results: list[SearchResult]) -> str:
    if not results:
        return f'搜索「{query}」没有找到结果。'
    lines = [f'搜索「{query}」的结果：']
    for i, r in enumerate(results, 1):
        lines.append(f'[{i}] {r.title}\n链接：{r.url}\n摘要：{r.snippet or "（无）"}')
    return '\n\n'.join(lines)

