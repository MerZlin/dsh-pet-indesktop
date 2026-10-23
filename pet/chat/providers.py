from __future__ import annotations
import base64
import functools
import json, ssl, threading, time, urllib.error, urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from .models import ProviderConfig
from . import agent_progress, agent_tools
from .agent_progress import ToolProgress

import re as _re

try:
    import certifi
except Exception:  # 未安装/未打进包时回退系统默认 CA 库
    certifi = None

def _make_ssl_context(verify: bool):
    """按配置构造 SSL 上下文：verify=False 跳过证书校验（本地网关/自签名）；
    verify=True 优先使用 certifi 的 CA 包（PyInstaller 需 --collect-all certifi）。

    构造结果按 ``verify`` 缓存：SSLContext 建好后只读复用是安全的，而
    ``create_default_context(cafile=...)`` 每次新建实测要 ~0.5 s（certifi 加载，
    2026-10-14 本机实测）——截图翻译/视觉问答这种"点一下就等"的短调用不该
    每次都付这笔钱。
    """
    if not verify:
        return ssl._create_unverified_context()
    return _verified_ssl_context()


@functools.lru_cache(maxsize=1)
def _verified_ssl_context():
    try:
        if certifi is not None:
            return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    return ssl.create_default_context()

def _is_cert_verify_error(reason) -> bool:
    text = str(reason).lower()
    return 'ssl' in text or 'certificate' in text or 'tls' in text

_CERT_HINT = '；如为代理/梯子拦截或自签名证书，可在 AI 设置中勾选"跳过 SSL 证书验证"后重试'


def build_browser_headers(extra: dict | None = None) -> dict[str, str]:
    """构造带浏览器特征的请求头，降低 Cloudflare 等 WAF 的机器人误判。

    urllib 默认 User-Agent 是 Python-urllib/3.x，容易被识别为脚本机器人
    （如 Cloudflare error 1010）。这里提供常见浏览器头，业务头经 extra 覆盖。
    """
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        'Cache-Control': 'no-cache',
        'Pragma': 'no-cache',
    }
    if extra:
        headers.update(extra)
    return headers


def test_connection(config, timeout: float = 10.0):
    """发送一个最小的非流式请求验证端点连通性（含 TLS 校验）。
    返回 (ok: bool, message: str)，供设置界面"测试连接"使用，不写入任何状态。"""
    try:
        endpoint = normalize_chat_endpoint(config.base_url, config.chat_path)
        payload = {'model': config.model, 'messages': [{'role': 'user', 'content': 'ping'}], 'max_tokens': 1, 'stream': False}
        headers = build_browser_headers({'Content-Type': 'application/json'})
        if config.api_key: headers['Authorization'] = f'Bearer {config.api_key}'
        req = urllib.request.Request(endpoint, data=json.dumps(payload, ensure_ascii=False).encode('utf-8'), headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=timeout, context=_make_ssl_context(config.verify_ssl)) as resp:
            resp.read(4096)
            return True, f'连接成功（HTTP {resp.status}）'
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode('utf-8', 'replace')
        msg = _safe_error_detail(detail)
        if exc.code in (401, 403): return False, f'认证失败（HTTP {exc.code}）：{msg}'
        return False, f'请求失败（HTTP {exc.code}）：{msg}'
    except urllib.error.URLError as exc:
        reason = exc.reason
        hint = _CERT_HINT if _is_cert_verify_error(reason) else ''
        return False, f'网络连接失败：{reason}{hint}'
    except OSError as exc:
        return False, f'网络请求失败：{exc}'

def normalize_chat_endpoint(base_url,chat_path='/v1/chat/completions'):
    base=str(base_url or '').strip().rstrip('/'); path=str(chat_path or '/v1/chat/completions').strip(); path=path if path.startswith('/') else '/'+path
    if base.endswith('/chat/completions'): return base
    # base 已带版本段（/v1、/v4 等 OpenAI 兼容路径，如智谱 /api/paas/v4）→ 只补 /chat/completions
    if path=='/v1/chat/completions' and _re.search(r'/v\d+$',base): return base+'/chat/completions'
    return base+path

class ProviderError(RuntimeError):
    def __init__(self,message,status=None): self.status=status; super().__init__(f'HTTP {status}: {message}' if status else message)

class SSEParser:
    def __init__(self): self._buffer=b''; self.done=False; self.finish_reason=None
    def feed_events(self,chunk:bytes):
        self._buffer+=chunk
        if len(self._buffer)>1024*1024: raise ProviderError('SSE 缓冲超过 1MB 上限（服务端未按事件分隔）')  # 审查 GLM-M5：防异常 provider 无界堆积
        out=[]
        while True:
            found=None
            for marker in (b'\r\n\r\n',b'\n\n'):
                i=self._buffer.find(marker)
                if i>=0: found=(i,marker); break
            if not found: break
            i,marker=found; event=self._buffer[:i]; self._buffer=self._buffer[i+len(marker):]; data=[]
            for line in event.replace(b'\r\n',b'\n').split(b'\n'):
                if line and not line.startswith(b':') and line.startswith(b'data:'): data.append(line[5:].lstrip().decode('utf-8','replace'))
            if not data: continue
            payload_text='\n'.join(data).strip()
            if not payload_text: continue  # 空 data: 心跳行（部分 OpenAI 兼容服务用作 keepalive），跳过不解析——否则 json.loads('') 中止整条流（审查 DS-L20）
            if payload_text=='[DONE]': self.done=True; continue
            try: payload=json.loads(payload_text)
            except json.JSONDecodeError as exc: raise ProviderError('Provider 返回了无效 JSON') from exc
            if isinstance(payload,dict) and payload.get('error'):
                err=payload['error']; msg=err.get('message','Provider 返回错误') if isinstance(err,dict) else err
                # 流内错误正文同样是服务端回显：过凭据闸再上抛
                raise ProviderError(agent_progress.safe_error_text(msg) or 'Provider 返回错误')
            choices=payload.get('choices',[]) if isinstance(payload,dict) else []
            if choices and isinstance(choices[0],dict):
                delta=choices[0].get('delta',{}) or {}
                if not isinstance(delta,dict): delta={}
                # reasoning_content：DeepSeek/智谱等思考模型的思维链；reasoning：OpenRouter 等网关的同义字段
                reasoning=delta.get('reasoning_content') or delta.get('reasoning')
                event={'content':str(delta.get('content') or ''),'reasoning':reasoning if isinstance(reasoning,str) else '','finish_reason':choices[0].get('finish_reason')}
                if event['finish_reason']: self.finish_reason=event['finish_reason']
                if event['content'] or event['reasoning'] or event['finish_reason']: out.append(event)
        return out
    def feed(self,chunk:bytes):
        """兼容旧接口：只返回正文增量。"""
        return [e['content'] for e in self.feed_events(chunk) if e['content']]

@dataclass(frozen=True)
class StreamEvent:
    """流中的非正文事件：kind='reasoning' 思考过程增量；kind='status' 联网等进度提示。
    正文增量仍以 str 产出，旧调用方（只拼接 str）不受影响。"""
    kind: str
    text: str


_WEEKDAYS='一二三四五六日'

def _today_text():
    now=datetime.now(); return f"{now:%Y-%m-%d} 星期{_WEEKDAYS[now.weekday()]} {now:%H:%M}"

def _sends_thinking_param(config) -> bool:
    """auto 模式下仅对 DeepSeek 官方地址发送 thinking 参数，避免严格校验参数的服务报错。"""
    return getattr(config,'thinking','auto')!='auto' or 'deepseek.com' in str(config.base_url or '').lower()

def thinking_payload(config, *, force_disable=False) -> dict[str,Any]:
    """DeepSeek V4 格式：thinking={'type':enabled/disabled}，reasoning_effort=low/high/max。"""
    mode=getattr(config,'thinking','auto')
    if force_disable:
        return {'thinking':{'type':'disabled'}} if _sends_thinking_param(config) else {}
    if mode=='enabled':
        return {'thinking':{'type':'enabled'},'reasoning_effort':getattr(config,'reasoning_effort','high') or 'high'}
    if mode=='disabled':
        return {'thinking':{'type':'disabled'}}
    return {}

_PLANNER_PROMPT=("你是联网检索助手，当前时间：{today}。请判断：回答用户最后一条消息，是否需要联网获取最新、实时或你不确定的事实信息"
    "（新闻、天气、价格、版本、赛事、政策、具体数据、某个人/产品/事件的现状等）。\n"
    "- 需要：调用 web_search 搜索，关键词要精炼，必要时换角度多搜几次；摘要信息不足时，可调用 web_fetch 阅读最相关的网页。\n"
    "- 不需要（闲聊、常识、写作、翻译、代码、情感陪伴等）：不要调用任何工具，直接回复「无需搜索」。\n"
    "你只负责收集资料，不要直接回答用户的问题。")
_CONTEXT_PROMPT=("【{title}】（当前时间：{today}；以下资料是刚刚获取的）\n\n{notes}\n\n"
    "请结合以上资料回答用户最新的问题：优先采用资料中的最新信息；资料与你已有知识冲突时以资料为准；资料不足以回答时如实说明。"
    "如果引用了资料，在回答末尾用「参考来源」简短列出对应链接。")
#: 资料段标题：只有网络工具时沿用旧口径（「联网搜索结果」），混入本地/记忆工具时
#: 换成通用口径——标题对不上内容会误导模型。
_TITLE_WEB='联网搜索结果'
_TITLE_TOOLS='工具返回资料'
_MAX_CALLS_PER_ROUND=4
_MAX_NOTES_CHARS=24000

def _text_of(content) -> str:
    if isinstance(content,str): return content
    if isinstance(content,list):
        parts=[]
        for item in content:
            if isinstance(item,dict) and item.get('type')=='text': parts.append(str(item.get('text','')))
            elif isinstance(item,dict) and item.get('type')=='image_url': parts.append('[图片]')
        return '\n'.join(parts)
    return str(content or '')

def _recent_dialogue(messages, limit=6, max_chars=2000):
    out=[]
    for m in messages:
        if not isinstance(m,dict) or m.get('role') not in ('user','assistant'): continue
        text=_text_of(m.get('content')).strip()
        if text: out.append({'role':m['role'],'content':text[-max_chars:]})
    out=out[-limit:]
    while out and out[0]['role']!='user': out.pop(0)
    return out

def inject_search_context(messages, notes: str, title: str = _TITLE_WEB):
    """把工具返回的资料并入首条 system 消息（无 system 时插到最前），不改动原列表。"""
    block=_CONTEXT_PROMPT.format(title=title or _TITLE_WEB, today=_today_text(), notes=notes)
    messages=[dict(m) if isinstance(m,dict) else m for m in messages]
    if messages and isinstance(messages[0],dict) and messages[0].get('role')=='system' and isinstance(messages[0].get('content'),str):
        messages[0]['content']=(messages[0]['content'].rstrip()+'\n\n'+block).strip()
    else:
        messages.insert(0,{'role':'system','content':block})
    return messages


_VISION_FAILURE_NOTE = (
    '看图失败（{reason}），本轮没拿到画面描述，需要的话可以用本地文字识别再看一次。'
)


def _vision_failure_reason(exc) -> str:
    """失败原因只按异常类型/HTTP 状态分类，绝不回显 URL、Key 或异常原文。"""
    seen=set(); current=exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, urllib.error.HTTPError):
            return f'HTTP {current.code}'
        current=getattr(current,'__cause__',None)
    if isinstance(exc,TimeoutError):
        return '请求超时'
    if isinstance(exc,OSError):
        return '网络连接失败'
    if isinstance(exc,(ValueError,KeyError,TypeError)):
        return '响应格式异常'
    return '视觉服务返回错误'


def _audit_vision(config, *, ok, code, index, result_chars, duration_ms) -> None:
    """视觉描述进上下文前先落审计（模型可见 ⟺ 已记录）；审计器缺失时静默跳过。"""
    runtime=getattr(config,'agent',None)
    audit=getattr(runtime,'audit',None) if runtime is not None else None
    if audit is None:
        return
    audit.record('screen_look_describe', {'image_index': int(index)}, ok,
                 int(result_chars), float(duration_ms), code=code)


def _describe_pending_with_vision(pending, config) -> str:
    """独立视觉端点逐图取描述；失败只写明确说明，绝不回退聊天端点。

    返回已用 ``wrap_untrusted`` 包裹的描述资料段（可能同时含成功描述与失败说明）。
    """
    notes=[]
    for index, image in enumerate(pending, 1):
        started=time.perf_counter()
        try:
            from .. import vision as vision_mod
            png=bytes(getattr(image,'png',b'') or b'')
            if not png:
                raise ValueError('empty screenshot')
            question=str(getattr(image,'question','') or '').strip()
            user_text=question or '请用一两句话描述这张截图的内容。'
            vision_messages=[{'role':'user','content':[
                {'type':'text','text':user_text},
                {'type':'image_url','image_url':{
                    'url':'data:image/png;base64,'+base64.b64encode(png).decode('ascii')}},
            ]}]
            description=str(vision_mod.post_vision_messages(vision_messages, config) or '').strip()
            if not description:
                raise ValueError('empty description')
            notes.append(agent_tools.wrap_untrusted(f'截图 {index} 描述：{description}'))
            _audit_vision(config, ok=True, code='', index=index,
                          result_chars=len(description),
                          duration_ms=(time.perf_counter()-started)*1000.0)
        except Exception as exc:  # noqa: BLE001 - 视觉边界：失败必须收口成可读说明
            reason=_vision_failure_reason(exc)
            notes.append(agent_tools.wrap_untrusted(_VISION_FAILURE_NOTE.format(reason=reason)))
            _audit_vision(config, ok=False, code='vision_endpoint_failed', index=index,
                          result_chars=0,
                          duration_ms=(time.perf_counter()-started)*1000.0)
    return '\n\n---\n\n'.join(notes)


class OpenAICompatibleProvider:
    def _open(self,payload,config,accept):
        endpoint=normalize_chat_endpoint(config.base_url,config.chat_path)
        headers=build_browser_headers({'Content-Type':'application/json','Accept':accept})
        if config.api_key: headers['Authorization']=f'Bearer {config.api_key}'
        req=urllib.request.Request(endpoint,data=json.dumps(payload,ensure_ascii=False).encode('utf-8'),headers=headers,method='POST')
        try: return urllib.request.urlopen(req,timeout=config.timeout,context=_make_ssl_context(config.verify_ssl))
        except urllib.error.HTTPError as exc:
            detail=exc.read(2048).decode('utf-8','replace'); raise ProviderError(_safe_error_detail(detail),exc.code) from exc
        except urllib.error.URLError as exc:
            reason=exc.reason; hint=_CERT_HINT if _is_cert_verify_error(reason) else ''
            raise ProviderError(f'网络连接失败：{reason}{hint}') from exc
        except OSError as exc: raise ProviderError(f'网络请求失败：{exc}') from exc

    def stream(self,messages:list[dict[str,Any]],config:ProviderConfig,cancel_event:threading.Event,response_holder:list|None=None)->Iterator[str]:
        # 工具循环：注册表按 config 装配（联网搜索开关 + chat_agent_* 全局键），
        # 一个可用工具都没有时返回 None，走与"没有工具"逐调用一致的路径。
        registry=agent_tools.build_registry(config)
        if registry is not None and not cancel_event.is_set():
            notes,title=yield from self._tool_rounds(messages,config,cancel_event,response_holder,registry)
            if cancel_event.is_set(): return
            if notes:
                messages=inject_search_context(messages,notes,title=title)
                yield StreamEvent('status','已获取资料，正在组织回答…')
            # v1-beta：截图按视觉能力分流。能内联（同聊天模型）才挂进最终用户消息；
            # 独立/派生视觉端点先逐图取描述，再以「截图描述」资料段并入系统提示；
            # 两条路都不可用时 fail-closed，绝不把图改挂到聊天端点兜底。
            runtime=getattr(config,'agent',None)
            pending=getattr(runtime,'pending_images',None) if runtime is not None else None
            if pending:
                from .agent_screen import (
                    VISION_ROUTE_CHAT_INLINE,
                    VISION_ROUTE_ENDPOINT,
                    vision_route,
                )
                route=vision_route(config)
                if route==VISION_ROUTE_CHAT_INLINE:
                    from .agent_screen import attach_pending_images
                    messages=attach_pending_images(messages,pending)
                elif route==VISION_ROUTE_ENDPOINT:
                    description_notes=_describe_pending_with_vision(pending,config)
                    if description_notes:
                        messages=inject_search_context(messages,description_notes,title='截图描述')
                        yield StreamEvent('status','已获取截图描述，正在组织回答…')
                else:
                    description_notes=agent_tools.wrap_untrusted(
                        _VISION_FAILURE_NOTE.format(reason='视觉服务未配置'))
                    _audit_vision(config, ok=False, code='vision_endpoint_failed',
                                  index=0, result_chars=0, duration_ms=0.0)
                    messages=inject_search_context(messages,description_notes,title='截图描述')
        yield from self._stream_answer(messages,config,cancel_event,response_holder)

    def _stream_answer(self,messages,config,cancel_event,response_holder):
        payload:dict[str,Any]={'model':config.model,'messages':messages,'stream':True,'temperature':config.temperature,'max_tokens':config.max_tokens}
        payload.update(thinking_payload(config))
        response=self._open(payload,config,'text/event-stream')
        if response_holder is not None:
            response_holder.append(response)
        parser=SSEParser(); got_content=False; got_reasoning=False
        try:
            while not cancel_event.is_set():
                chunk=response.read(4096)
                if not chunk: break
                for event in parser.feed_events(chunk):
                    if cancel_event.is_set(): return
                    if event['reasoning']:
                        got_reasoning=True; yield StreamEvent('reasoning',event['reasoning'])
                    if event['content']:
                        got_content=True; yield event['content']
                if parser.done: break
        finally:
            try: response.close()
            except Exception: pass
        if got_reasoning and not got_content and parser.finish_reason=='length' and not cancel_event.is_set():
            raise ProviderError(f'深度思考用完了「最大输出 Token」（当前 {config.max_tokens}），还没来得及给出回答。请在 AI 设置 → 生成参数里调大（建议 8192 以上）。')

    def _complete_json(self,payload,config,response_holder):
        response=self._open(payload,config,'application/json')
        if response_holder is not None: response_holder.append(response)
        try: raw=response.read(4*1024*1024)
        finally:
            try: response.close()
            except Exception: pass
        try: data=json.loads(raw.decode('utf-8','replace'))
        except ValueError as exc: raise ProviderError('Provider 返回了无效 JSON') from exc
        if isinstance(data,dict) and data.get('error'):
            err=data['error']
            msg=err.get('message','Provider 返回错误') if isinstance(err,dict) else err
            # 200 里的 error 体同样是服务端回显：过凭据闸再上抛
            raise ProviderError(agent_progress.safe_error_text(msg) or 'Provider 返回错误')
        try: return data['choices'][0]['message'] or {}
        except (KeyError,IndexError,TypeError) as exc: raise ProviderError('Provider 返回格式不符合 Chat Completions') from exc

    def _tool_rounds(self,messages,config,cancel_event,response_holder,registry):
        """工具阶段：非思考模式 + 工具调用，让模型决定调哪个工具、调几轮。

        返回 (资料文本, 资料段标题)：不需要任何工具时资料为空串。
        单独走一轮非思考请求，而不是在正式回答里挂 tools：DeepSeek 思考模式带 tools 时
        要求回传历史所有轮次的 reasoning_content（缺失即 400），而会话历史并不保存思维链。

        v4 播报（`.scratch/personal-agent/SPEC-v4-progress-persona.md`）：模型在这
        同一轮里顺手写一句面向用户的 ``public_status``（``content`` 字段），角色固定在
        社区共识的大肥鱼（``agent_progress.FEIDA_YU_STYLE``）——**不新增任何 LLM 请求**，
        每句话仍按真实事件现写。它只被挂到**真实的**工具开始事件上（``attach_voice``），
        成功/失败/拒绝行永远由本地结构化事件落定；上一轮有失败/拒绝、或工具属于高风险
        一档时不采用模型句子（不许把失败说成成功，也不在要确认的动作上耍梗）。模型没给/
        给畸形/越界（场景卡、角色卡回声、绝对路径、心声超标）→ 用中性真实状态兜底，
        工具照常执行。"""
        agent_mode=not agent_tools.web_only(registry)
        title=_TITLE_TOOLS if agent_mode else _TITLE_WEB
        dialogue=_recent_dialogue(messages)
        if not dialogue: return '',title
        runtime=getattr(config,'agent',None)
        # 两档禁播片段：`status_guard`（场景卡，宽松 4 字阈值）与
        # `status_guard_strict`（在场人物卡，姓名不做阈值）。哪一档给哪些字段由可信端
        # 决定并显式传下来（`config.agent_status_guard_strict`），provider 不猜字段。
        status_guard=tuple(getattr(runtime,'status_guard',()) or ())
        status_guard_strict=tuple(str(item) for item in
                                  (getattr(config,'agent_status_guard_strict',()) or ())
                                  if str(item or '').strip())
        narrator=agent_progress.narrator_for_config(config)
        prompt=(agent_tools.planner_prompt(registry) if agent_mode else _PLANNER_PROMPT).format(today=_today_text())
        planner=[{'role':'system','content':prompt},*dialogue]
        tools=registry.schemas(); rounds=agent_tools.max_rounds(config)
        notes=[]; used=0; searched=False; previous_failed=False
        yield StreamEvent('status','正在判断是否需要使用工具…' if agent_mode else '正在判断是否需要联网…')
        for round_no in range(rounds):
            if cancel_event.is_set(): return '',title
            payload={'model':config.model,'messages':planner,'tools':tools,'tool_choice':'auto','stream':False,'max_tokens':1024,'temperature':0.3}
            payload.update(thinking_payload(config,force_disable=True))
            try: msg=self._complete_json(payload,config,response_holder)
            except ProviderError as exc:
                if cancel_event.is_set(): return '',title
                label='工具调用' if agent_mode else '联网检索'
                if round_no==0:
                    # 错误正文来自服务端，可能回显 API key：这一行进 activity 并随回答
                    # 落盘，所以**必须过凭据闸**（`safe_error_text` 命中即整段替换）。
                    # 失败本身照旧播报——不许为了安全把失败吞掉。
                    yield StreamEvent('status',f'{label}不可用（{agent_progress.safe_error_text(exc)}），将直接回答')
                    return '',title
                # 后续轮失败同样必须看得见（第四轮复审）：旧实现直接 `break`，于是
                # 「第一轮工具成功 + 第二轮 planner 挂了」在界面上和「一切正常」没有
                # 区别，用户以为资料是完整的。说清是哪一轮失败、以及接下来怎么答。
                yield StreamEvent(
                    'status',
                    f'第 {round_no+1} 轮{label}失败'
                    f'（{agent_progress.safe_error_text(exc)}），改用已有资料回答')
                break
            calls=[c for c in (msg.get('tool_calls') or []) if isinstance(c,dict) and isinstance(c.get('function'),dict)][:_MAX_CALLS_PER_ROUND]
            if not calls: break
            searched=True
            # 模型这一轮的人设播报：只在上一轮全部成功时才采用（失败必须失败）。
            voice='' if previous_failed else agent_progress.validate_public_status(
                msg.get('content'),guard=status_guard,guard_strict=status_guard_strict)
            previous_failed=False
            assistant={'role':'assistant','content':msg.get('content') or '','tool_calls':calls}
            if msg.get('reasoning_content'): assistant['reasoning_content']=msg['reasoning_content']
            planner.append(assistant)
            for index,call in enumerate(calls):
                if cancel_event.is_set(): return '',title
                fn=call['function']
                try: args=json.loads(fn.get('arguments') or '{}')
                except ValueError: args={}
                if not isinstance(args,dict): args={}
                # 执行 + 不可信标记 + 审计 + 结构化进度都在注册表里，这里只管编排
                outcome=None
                for item in registry.run_stream(str(fn.get('name','')),args):
                    if isinstance(item,ToolProgress):
                        if index==0: item=agent_progress.attach_voice(item,voice)
                        for line in narrator.narrate(item):
                            yield StreamEvent('status',line)
                    else:
                        outcome=item
                if outcome is None:  # 注册表必然以 ToolOutcome 收口；防御未来改动
                    continue
                if not outcome.ok: previous_failed=True
                if outcome.ok and used<_MAX_NOTES_CHARS:
                    notes.append(outcome.text[:_MAX_NOTES_CHARS-used]); used+=len(notes[-1])
                planner.append({'role':'tool','tool_call_id':str(call.get('id','')),'content':outcome.text})
        else:
            # 轮数用尽但模型还在调工具：如实说一句再收口，不无声截断
            yield StreamEvent('status',f'　已达工具调用轮数上限（{rounds} 轮），先按现有资料回答')
        for line in narrator.flush():  # 收口：把合并掉的次数补成一句如实计数
            yield StreamEvent('status',line)
        if not searched:
            yield StreamEvent('status','无需工具，直接回答' if agent_mode else '无需联网，直接回答')
        return '\n\n---\n\n'.join(notes),title

def _safe_error_detail(raw):
    """HTTP 错误正文 → 可播报的一句话（**过凭据闸**，命中整段替换成安全摘要）。

    服务端会把请求内容回显进 `error.message`（包括它收到的 API key），而这句话会进
    `StreamEvent('status')` → 气泡 activity → 随回答落盘。闸在
    `agent_progress.safe_error_text`（与记忆闸同一个检测器），这里只是它的调用点。
    """
    text=' '.join(str(raw or '').split())
    try:
        data=json.loads(raw)
        if isinstance(data,dict) and isinstance(data.get('error'),dict):
            return agent_progress.safe_error_text(data['error'].get('message','Provider 请求失败'))
    except Exception: pass
    return agent_progress.safe_error_text(text)[:300] or 'Provider 请求失败'
