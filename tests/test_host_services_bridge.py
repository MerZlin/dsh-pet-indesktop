# -*- coding: utf-8 -*-
"""W11-WEBBRIDGE：宿主协助进程（搜索结果页这条真实抓取路径）的类型化回答。

三条口径（`evidence/45/H0-SOL-RULING-2026-11-16.md` ③ 与 §4.3 第 1/5 条）：

1. **解析失败不许报成"没有结果"。** 页面改版是「我读不出来」，不是「网上没有这件事」；
   验证码/安全验证要说成「被挡住」，不许合并成一句"零结果"。
2. **实际用的引擎要说出来。** 免 Key 引擎之间有条既有兜底链（`_FREE_FALLBACK`），
   它换引擎时结果里的 `engineUsed` 与 `fallbackFrom` 必须跟着换——不偷偷改变搜索外发对象。
3. **真实抓取路径覆盖到解析层。** 下面用**受控本地 HTML**（`tests/fixtures_host_services/`）
   走 `pet/chat/web_search.py::search` 的真实分支（含 GBK 解码与验证码检测），只在
   **传输边界**（`network_policy.fetch_with_retry`）换掉出网那一步。

为什么夹具不是一份真实抓下来的百度页：见 `tests/fixtures_host_services/baidu-results.html`
文件头三条理由（第三方内容与授权、改版即过期、抓真实页需要真实出网且可能被人机验证挡住）。
真实页面今天是否还长成这样，只能由真实出网的验收回答（E3），本文件不冒充它。
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from pet.assistant import host_services
from pet.chat import network_policy as np
from pet.chat import web_search

FIXTURES = Path(__file__).resolve().parent / "fixtures_host_services"
REPO_ROOT = Path(__file__).resolve().parent.parent


def _page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class _Payload:
    """`network_policy.fetch_with_retry` 交回来的那一份（只被读 raw / content_type）。"""

    def __init__(self, raw: bytes, content_type: str):
        self.raw = raw
        self.content_type = content_type


class _Report:
    attempts = 1
    reasons: tuple = ()
    stopped = False
    stop_reason = ''


def _serve_page(monkeypatch, raw: bytes, content_type: str = 'text/html; charset=utf-8'):
    """把出网那一步换成本地字节；其余（解码、验证码检测、解析、分类）全是产品代码。"""
    calls: list[str] = []

    def fake_fetch(url, **kwargs):
        calls.append(str(url))
        return _Payload(raw, content_type), _Report()

    monkeypatch.setattr(web_search.np, 'fetch_with_retry', fake_fetch)
    return calls


def _serve_failure(monkeypatch, message: str):
    def fake_fetch(url, **kwargs):
        raise web_search.WebSearchError(message)

    monkeypatch.setattr(web_search.np, 'fetch_with_retry', fake_fetch)


# --------------------------------------------------------------- 引擎名单同源
def test_the_host_engines_are_exactly_the_engines_the_product_scrapes():
    """宿主桥只服务**抓取式**引擎；API 型后端继续走 Rust 原生实现（不替换既有后端）。"""
    assert host_services.HARNESS_WEB_SEARCH_HOST_ENGINES == ("baidu", "bing", "duckduckgo")
    from pet.chat import models as chat_models

    keyed = tuple(getattr(chat_models, 'WEB_SEARCH_KEYED_ENGINES', ()))
    assert not set(host_services.HARNESS_WEB_SEARCH_HOST_ENGINES) & set(keyed), keyed
    assert set(host_services.HARNESS_WEB_SEARCH_HOST_ENGINES) <= set(
        getattr(chat_models, 'WEB_SEARCH_ENGINES', ())), "宿主桥不许服务产品里不存在的引擎"


# --------------------------------------------------------------- 四种形状（C4/C5）
def test_a_results_page_becomes_typed_results_with_the_hosts_own_parser(monkeypatch):
    calls = _serve_page(monkeypatch, _page('baidu-results.html').encode('utf-8'))
    reply = host_services.search('小组件 文档', engine='baidu', limit=5, allow_fallback=False)

    assert reply['ok'] is True, reply
    assert reply['outcome'] == host_services.OUTCOME_RESULTS, reply
    assert reply['engine'] == 'baidu' and reply['engineUsed'] == 'baidu', reply
    assert reply['fallbackFrom'] is None, reply
    titles = [item['title'] for item in reply['results']]
    urls = [item['url'] for item in reply['results']]
    # 两条真结果留下，站内结果与 nourl 结果被剔掉（这是解析器既有的判断，没有放宽）
    assert titles == ['小组件文档： 快速开始', '发布说明 4.5'], titles
    assert urls == ['https://www.example.com/docs/widget',
                    'https://www.example.org/release/notes'], urls
    assert reply['results'][0]['snippet'], reply['results'][0]
    assert calls and 'baidu.com/s?' in calls[0], calls
    assert reply['elapsedMs'] >= 0, reply


def test_a_page_with_no_result_nodes_is_an_empty_answer(monkeypatch):
    _serve_page(monkeypatch, _page('baidu-empty.html').encode('utf-8'))
    reply = host_services.search('zzz-no-such-string', engine='baidu', allow_fallback=False)
    assert reply['ok'] is True, reply
    assert reply['outcome'] == host_services.OUTCOME_EMPTY, reply
    assert reply['results'] == [], reply


def test_a_reshaped_page_is_a_parse_error_and_never_an_empty_result(monkeypatch):
    """容器还在、解析器要的节点没了 ⇒ 解析失败。这一条是 C4 的核心判据。"""
    _serve_page(monkeypatch, _page('baidu-reshaped.html').encode('utf-8'))
    reply = host_services.search('小组件 文档', engine='baidu', allow_fallback=False)
    assert reply['ok'] is False, reply
    assert reply['outcome'] == host_services.OUTCOME_PARSE_ERROR, reply
    assert reply['outcome'] != host_services.OUTCOME_EMPTY, "解析失败不许报成没有结果"
    assert reply['reason'], "要给得出人话的原因"
    assert '改版' in reply['reason'] or '解析' in reply['reason'], reply['reason']
    assert reply['results'] == [], reply


# --------------------------------------------------- 结构未知 vs 明确空态（X2 §16.8）
#
# 判据（`docs/design/FEIYU-T0-AGENT-DESIGN.md` §16.8 第三段）：
#   搜索结果必须分清**明确空态**与**解析器不认识整页**；当前"零已知容器直接 empty"的那个
#   分支不能证明网上无结果。所以：
#     * `empty` 只能由**页面自己的空态证据**支撑（页面写明没有结果）；
#     * 一个已知容器都没有、又没有任何空态证据 ⇒ `parse_error`（结构不认识），不许报 empty；
#     * 主引擎"结构不认识"不是"搜完了"，备用引擎该问还得问。
def test_an_unknown_layout_is_a_parse_error_and_never_an_empty_answer(monkeypatch):
    """0 个已知容器 + 页面自己写着"有 12,300 条结果" ⇒ 结构不认识，不是"网上没有"。"""
    _serve_page(monkeypatch, _page('baidu-unknown-layout.html').encode('utf-8'))
    reply = host_services.search('小组件 最新版', engine='baidu', allow_fallback=False)
    assert reply['outcome'] != host_services.OUTCOME_EMPTY, (
        '零已知容器不能证明网上没有结果', reply)
    assert reply['outcome'] == host_services.OUTCOME_PARSE_ERROR, reply
    assert reply['ok'] is False, reply
    assert reply['results'] == [], reply
    assert '结构' in reply['reason'], reply['reason']
    # 容器数与"页面自己说有结果"这两条事实要留在人话里（不许只说一句"读不出来"）
    assert '0 个' in reply['reason'], reply['reason']
    assert '12,300' in reply['reason'] or '有结果' in reply['reason'], reply['reason']


def test_a_client_rendered_shell_without_any_evidence_is_not_an_empty_answer(monkeypatch):
    """既没有已知容器、也没有任何"有/没有结果"字样 ⇒ 结构不认识（最纯粹的未知形态）。"""
    _serve_page(monkeypatch, _page('baidu-unknown-layout-silent.html').encode('utf-8'))
    reply = host_services.search('小组件 最新版', engine='baidu', allow_fallback=False)
    assert reply['outcome'] == host_services.OUTCOME_PARSE_ERROR, reply
    assert reply['outcome'] != host_services.OUTCOME_EMPTY, reply
    assert '结构' in reply['reason'], reply['reason']


def test_only_an_explicit_empty_state_produces_an_empty_answer(monkeypatch):
    """`empty` 必须由**页面自己的空态证据**支撑；这里逐引擎把证据与结论钉在一起。"""
    evidence = web_search.EMPTY_STATE_MARKERS
    for engine, fixture in (('baidu', 'baidu-empty.html'),
                            ('duckduckgo', 'duckduckgo-empty.html')):
        _serve_page(monkeypatch, _page(fixture).encode('utf-8'))
        reply = host_services.search('zzz-no-such-string', engine=engine,
                                     allow_fallback=False)
        assert reply['ok'] is True, (engine, reply)
        assert reply['outcome'] == host_services.OUTCOME_EMPTY, (engine, reply)
        assert reply['results'] == [], (engine, reply)
        # 结论要引得出证据：命中的那一条空态标志必须出现在原因里
        hit = next(marker for marker in evidence[engine] if marker in _page(fixture))
        assert hit in reply['reason'], (engine, hit, reply['reason'])
        # 旧的那句无证据断言必须消失（"页面正常"不是我们能说的事实）
        assert '页面正常' not in reply['reason'], reply['reason']


def test_an_unknown_primary_layout_still_asks_the_fallback_engine(monkeypatch):
    """主引擎结构不认识 ≠ 这次搜索结束：备用引擎该问还得问，且两条 attempt 都留着。"""
    pages = {
        'baidu': _page('baidu-unknown-layout.html').encode('utf-8'),
        'duckduckgo': (
            '<div class="result results_links">'
            '<a class="result__a" href="https://www.example.com/ddg">备用引擎的答案</a>'
            '<a class="result__snippet">这条是备用引擎给的。</a>'
            '</div>'
        ).encode('utf-8'),
    }

    def fake_fetch(url, **kwargs):
        engine = 'duckduckgo' if 'duckduckgo' in url else 'baidu'
        return _Payload(pages[engine], 'text/html; charset=utf-8'), _Report()

    monkeypatch.setattr(web_search.np, 'fetch_with_retry', fake_fetch)
    reply = host_services.search('小组件 最新版', engine='baidu', allow_fallback=True)
    assert reply['outcome'] == host_services.OUTCOME_RESULTS, reply
    assert reply['engine'] == 'baidu', reply
    assert reply['engineUsed'] == 'duckduckgo', reply
    assert reply['fallbackFrom'] == 'baidu', reply
    attempts = [(item['engine'], item['outcome']) for item in reply['attempts']]
    assert attempts == [('baidu', host_services.OUTCOME_PARSE_ERROR),
                        ('duckduckgo', host_services.OUTCOME_RESULTS)], attempts


def test_a_page_with_both_container_and_empty_state_markers_stays_a_parse_error(monkeypatch):
    """两种证据同时出现时取**更保守**的那一边：容器在却没读出来 ⇒ 解析失败，不报空态。

    真页面上这种组合很罕见（空态页通常没有结果容器），但判据必须有确定的先后：
    "容器在、节点变了"是具体的故障点，比一句页面文案更该被报出来。
    """
    page = ('<html><body>'
            '<div class="result c-container" id="1" mu="https://www.example.com/a">'
            '<div class="title">改版后的标题节点</div></div>'
            '<div class="nors">抱歉，没有找到与 x 相关的结果。</div>'
            '</body></html>')
    _serve_page(monkeypatch, page.encode('utf-8'))
    reply = host_services.search('小组件 最新版', engine='baidu', allow_fallback=False)
    assert reply['outcome'] == host_services.OUTCOME_PARSE_ERROR, reply
    assert reply['outcome'] != host_services.OUTCOME_EMPTY, reply
    assert '1 个' in reply['reason'], reply['reason']


def test_the_empty_state_table_also_covers_bing(monkeypatch):
    """空态表三条引擎都要有活证据，不能只对 baidu 生效（表里躺一条没人走的分支就是死开关）。"""
    # (a) 明确空态：页面自己写 `b_no` + "There are no results"
    _serve_page(monkeypatch, (
        '<html><body><span class="sb_count">0 results</span>'
        '<ul class="b_results"><li class="b_no">There are no results for x</li></ul>'
        '</body></html>').encode('utf-8'))
    reply = host_services.search('zzz-no-such-string', engine='bing', allow_fallback=False)
    assert reply['outcome'] == host_services.OUTCOME_EMPTY, reply
    assert 'b_no' in reply['reason'], reply['reason']

    # (b) 结构不认识：没有 `b_algo` 容器，但页面自己说 results
    _serve_page(monkeypatch, (
        '<html><body><span class="sb_count">About 12,300 results</span>'
        '<div class="b_algo-new">改版后的结果节点</div>'
        '</body></html>').encode('utf-8'))
    reply = host_services.search('小组件 最新版', engine='bing', allow_fallback=False)
    assert reply['outcome'] == host_services.OUTCOME_PARSE_ERROR, reply
    assert 'sb_count' in reply['reason'], reply['reason']


def test_the_empty_state_markers_are_not_a_second_parser():
    """空态/结构证据只是**页面声明的标志表**：按引擎给几个子串，不抽结果、不认识新引擎。"""
    assert set(web_search.EMPTY_STATE_MARKERS) <= set(web_search.RESULT_MARKERS), (
        '空态标志表不许认识解析器不认识的引擎')
    for engine, markers in web_search.EMPTY_STATE_MARKERS.items():
        assert markers, engine
        assert all(isinstance(item, str) and item for item in markers), (engine, markers)


def test_a_captcha_page_is_reported_as_blocked(monkeypatch):
    _serve_page(monkeypatch, _page('baidu-blocked.html').encode('utf-8'))
    reply = host_services.search('小组件 文档', engine='baidu', allow_fallback=False)
    assert reply['ok'] is False, reply
    assert reply['outcome'] == host_services.OUTCOME_BLOCKED, reply
    assert '验证' in reply['reason'], reply['reason']
    assert reply['results'] == [], reply


def test_a_transport_failure_is_a_network_error(monkeypatch):
    _serve_failure(monkeypatch, '网络连接失败：timed out')
    reply = host_services.search('小组件 文档', engine='baidu', allow_fallback=False)
    assert reply['ok'] is False, reply
    assert reply['outcome'] == host_services.OUTCOME_NETWORK_ERROR, reply
    assert reply['results'] == [], reply


def test_a_gbk_results_page_decodes_to_real_chinese(monkeypatch):
    """老页面是 GBK：解出来的必须是中文本身，不是替换字符（C5）。

    "标了乱码就算过"不算过——所以这里逐字比对标题与摘要，并且断言没有 U+FFFD。
    """
    page = _page('baidu-results.html')
    charset = '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'
    assert charset in page
    gbk_page = page.replace(charset, '<meta http-equiv="Content-Type" '
                                     'content="text/html; charset=gbk">')
    _serve_page(monkeypatch, gbk_page.encode('gbk'), 'text/html; charset=gbk')

    reply = host_services.search('小组件 文档', engine='baidu', allow_fallback=False)
    assert reply['outcome'] == host_services.OUTCOME_RESULTS, reply
    titles = [item['title'] for item in reply['results']]
    assert titles == ['小组件文档： 快速开始', '发布说明 4.5'], titles
    for item in reply['results']:
        assert '\ufffd' not in item['title'] and '\ufffd' not in item['snippet'], item


# --------------------------------------------------------------- 兜底链要说实话
def test_the_fallback_engine_is_named_instead_of_silently_swapped(monkeypatch):
    """主引擎被挡住、备用引擎给了结果 ⇒ `engineUsed` 必须是备用引擎，且记下从哪来。"""
    pages = {
        'baidu': _page('baidu-blocked.html').encode('utf-8'),
        'duckduckgo': (
            '<div class="result results_links">'
            '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.example.com%2Fddg">'
            '备用引擎的答案</a>'
            '<a class="result__snippet">这条是备用引擎给的。</a>'
            '</div>'
        ).encode('utf-8'),
    }

    def fake_fetch(url, **kwargs):
        engine = 'duckduckgo' if 'duckduckgo' in url else 'baidu'
        return _Payload(pages[engine], 'text/html; charset=utf-8'), _Report()

    monkeypatch.setattr(web_search.np, 'fetch_with_retry', fake_fetch)
    reply = host_services.search('小组件 文档', engine='baidu', allow_fallback=True)
    assert reply['ok'] is True, reply
    assert reply['outcome'] == host_services.OUTCOME_RESULTS, reply
    assert reply['engine'] == 'baidu', reply
    assert reply['engineUsed'] == 'duckduckgo', reply
    assert reply['fallbackFrom'] == 'baidu', reply
    assert [item['url'] for item in reply['results']] == ['https://www.example.com/ddg'], reply
    # 每一次尝试都留着，不合并成一句
    attempts = [(item['engine'], item['outcome']) for item in reply['attempts']]
    assert attempts == [('baidu', host_services.OUTCOME_BLOCKED),
                        ('duckduckgo', host_services.OUTCOME_RESULTS)], attempts


def test_without_the_fallback_switch_the_engine_that_was_asked_is_the_only_one_searched(monkeypatch):
    """`allow_fallback=False` 时一个字节都不许打到别的引擎上。"""
    calls = _serve_page(monkeypatch, _page('baidu-blocked.html').encode('utf-8'))
    reply = host_services.search('小组件 文档', engine='baidu', allow_fallback=False)
    assert reply['outcome'] == host_services.OUTCOME_BLOCKED, reply
    assert len(calls) == 1, calls
    assert [item['engine'] for item in reply['attempts']] == ['baidu'], reply['attempts']


# --------------------------------------------------------------- 协议（stdio）
def test_a_request_gets_a_reply_on_stdout_and_nothing_else(monkeypatch):
    _serve_page(monkeypatch, _page('baidu-results.html').encode('utf-8'))
    request = {'version': 1, 'requestId': 'req-1', 'operation': 'search',
               'query': '小组件 文档', 'engine': 'baidu', 'limit': 3}
    source = io.StringIO(json.dumps(request, ensure_ascii=False))
    sink = io.StringIO()
    assert host_services.serve_stdio(source, sink) == 0
    lines = [line for line in sink.getvalue().splitlines() if line.strip()]
    assert len(lines) == 1, lines
    reply = json.loads(lines[0])
    assert reply['requestId'] == 'req-1', reply
    assert reply['outcome'] == host_services.OUTCOME_RESULTS, reply


def test_an_unreadable_request_is_answered_with_a_typed_refusal():
    for bad in ('not json', json.dumps([]), json.dumps({'operation': 'search'}),
                json.dumps({'version': 99, 'operation': 'search'})):
        source = io.StringIO(bad)
        sink = io.StringIO()
        assert host_services.serve_stdio(source, sink) == 0, bad
        lines = [line for line in sink.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1, (bad, lines)
        reply = json.loads(lines[0])
        assert reply['ok'] is False, (bad, reply)
        assert reply['outcome'] == host_services.OUTCOME_INVALID_REQUEST, (bad, reply)
        assert reply['reason'], (bad, reply)


def test_an_empty_stream_is_not_a_request_and_produces_no_reply():
    """没有任何请求就不许编一条答复：一条凭空出现的答复会让调用方对不上 requestId。"""
    sink = io.StringIO()
    assert host_services.serve_stdio(io.StringIO(''), sink) == 0
    assert sink.getvalue() == ''
    sink = io.StringIO()
    assert host_services.serve_stdio(io.StringIO('\n \n'), sink) == 0
    assert sink.getvalue() == ''


def test_a_request_for_an_engine_the_host_does_not_serve_is_refused():
    request = {'version': 1, 'operation': 'search', 'query': 'x', 'engine': 'tavily'}
    reply = host_services.handle_request(request)
    assert reply['ok'] is False, reply
    assert reply['outcome'] == host_services.OUTCOME_INVALID_REQUEST, reply
    assert 'tavily' in reply['reason'], reply['reason']


# --------------------------------------------------------------- 命令形态
def test_the_helper_command_is_this_products_own_python_and_this_file():
    argv = host_services.helper_argv()
    assert argv and argv[0] == sys.executable, argv
    assert any(str(Path(item)) == str(Path(host_services.__file__).resolve())
               for item in argv[1:]), argv
    assert argv[-1] == host_services.SERVE_STDIO_ARG, argv


def test_the_frozen_entry_routes_the_host_service_before_building_the_pet():
    """冻结包里 exe 自己就是解释器：内部子命令必须在 import pet.app 之前分流。

    `pet/__main__.py` 在冻结包里不参与启动（见 `packaging/pet_entry.py` 的模块
    docstring），所以路由要登记在那份入口上；漏掉的形态是静默的——exe 收下参数、
    当无名参数忽略、照常拉起一只完整桌宠，而宿主桥那条链永远等不到回答。
    """
    entry = (REPO_ROOT / 'packaging' / 'pet_entry.py').read_text(encoding='utf-8')
    main_module = (REPO_ROOT / 'pet' / '__main__.py').read_text(encoding='utf-8')
    checks = (
        (entry, 'packaging/pet_entry.py', 'from pet.app import main'),
        (main_module, 'pet/__main__.py', 'from .app import main as app_main'),
    )
    for source, name, build_pet in checks:
        assert host_services.HOST_SERVICE_ARG in source, (
            f"{name} 没有分流 {host_services.HOST_SERVICE_ARG}：冻结包里宿主桥会拉起一只桌宠")
        # 用 rindex：两份入口的 docstring/注释里也提到过那行 import，第一次出现不是分流点。
        assert source.rindex(host_services.HOST_SERVICE_ARG) < source.rindex(build_pet), (
            f"{name} 的分流晚于 {build_pet}：桌宠会被先拉起来")


# --------------------------------------------------------------- 真实进程（E2）
def test_the_helper_really_runs_as_a_process_and_answers_over_the_same_protocol(monkeypatch, tmp_path):
    """真进程、真 stdin/stdout、真 JSON：协议不是只在同一个进程里成立。

    出网那一步在子进程里换成本地字节（用 `-c` 引导：产品代码一行不改、不开测试开关）。
    """
    import subprocess

    fixture = FIXTURES / 'baidu-results.html'
    code = (
        "import io, json, sys\n"
        "from pet.chat import web_search\n"
        "raw = open(sys.argv[1], 'rb').read()\n"
        "class _P: pass\n"
        "p = _P(); p.raw = raw; p.content_type = 'text/html; charset=utf-8'\n"
        "class _R: attempts = 1; reasons = (); stopped = False; stop_reason = ''\n"
        "web_search.np.fetch_with_retry = lambda url, **kw: (p, _R())\n"
        "from pet.assistant import host_services\n"
        "raise SystemExit(host_services.serve_stdio())\n"
    )
    request = json.dumps({'version': 1, 'requestId': 'process-1', 'operation': 'search',
                          'query': '小组件 文档', 'engine': 'baidu', 'limit': 5})
    env = dict(__import__('os').environ)
    env['PYTHONPATH'] = str(REPO_ROOT)
    completed = subprocess.run(
        [sys.executable, '-c', code, str(fixture)],
        input=request.encode('utf-8'), capture_output=True, timeout=120, env=env,
        cwd=str(tmp_path))
    assert completed.returncode == 0, completed.stderr.decode('utf-8', 'replace')
    # 读这一端按 UTF-8 解：字节必须是 UTF-8，中文标题才不会被半路换成替换字符。
    stdout = completed.stdout.decode('utf-8')
    reply = json.loads(stdout.strip().splitlines()[-1])
    assert reply['requestId'] == 'process-1', reply
    assert reply['outcome'] == host_services.OUTCOME_RESULTS, reply
    assert [item['title'] for item in reply['results']] == [
        '小组件文档： 快速开始', '发布说明 4.5'], reply


def test_the_module_itself_runs_as_a_script_and_answers_over_stdout(tmp_path):
    """源码态宿主桥就是"这个文件当脚本跑"：相对导入得过、字节得是 UTF-8、退出码 0。"""
    import subprocess

    script = Path(host_services.__file__).resolve()
    request = json.dumps({'version': 1, 'operation': 'search', 'engine': 'yandex',
                          'query': 'x'})
    completed = subprocess.run([sys.executable, str(script), host_services.SERVE_STDIO_ARG],
                               input=request.encode('utf-8'), capture_output=True,
                               timeout=120, cwd=str(tmp_path))
    assert completed.returncode == 0, completed.stderr.decode('utf-8', 'replace')
    reply = json.loads(completed.stdout.decode('utf-8').strip().splitlines()[-1])
    assert reply['outcome'] == host_services.OUTCOME_INVALID_REQUEST, reply
    assert 'yandex' in reply['reason'], reply


def test_the_pet_entry_point_routes_the_host_service_without_building_the_pet(tmp_path):
    """`python -m pet --host-service` 真的到了宿主桥（不是拉起一只桌宠）。

    冻结包走的是 `packaging/pet_entry.py` 里同一段分流，所以这条入口验证的正是冻结态的
    那条路。请求故意是一个"不需要出网就会被拒"的形状：这条用例零外发。
    """
    import subprocess

    request = json.dumps({'version': 1, 'operation': 'search', 'engine': 'tavily',
                          'query': 'x'})
    env = dict(__import__('os').environ)
    env['PYTHONPATH'] = str(REPO_ROOT)
    env['QT_QPA_PLATFORM'] = 'offscreen'
    completed = subprocess.run(
        [sys.executable, '-m', 'pet', '--host-service', '--request', request],
        capture_output=True, timeout=180, env=env, cwd=str(REPO_ROOT))
    assert completed.returncode == 0, completed.stderr.decode('utf-8', 'replace')
    reply = json.loads(completed.stdout.decode('utf-8').strip().splitlines()[-1])
    assert reply['outcome'] == host_services.OUTCOME_INVALID_REQUEST, reply
    assert reply['operation'] == 'search', reply
