from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from .roleplay_state import clean_state

def utc_now(): return datetime.now(timezone.utc).isoformat()

def _safe_float(v, default, lo=None, hi=None):
    """容错数值解析：配置被手改/损坏时回退默认值而不是抛异常。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if lo is not None: x = max(lo, x)
    if hi is not None: x = min(hi, x)
    return x

def _safe_int(v, default, lo=None, hi=None):
    try:
        x = int(float(v))
    except (TypeError, ValueError):
        return default
    if lo is not None: x = max(lo, x)
    if hi is not None: x = min(hi, x)
    return x


def _legacy_float(raw_value, product):
    """盘上旧值 → 非产品值才返回（用于原样写回）；无效/与产品值相同返回 None。"""
    if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
        return None
    value = float(raw_value)
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return value if value != product else None


def _legacy_int(raw_value, product):
    """同 :func:`_legacy_float`，只接受整数（JSON 里的 9 / 9.0 都算）。"""
    if isinstance(raw_value, bool):
        return None
    try:
        value = float(raw_value)
    except (TypeError, ValueError):
        return None
    if value != value or value in (float("inf"), float("-inf")) or not value.is_integer():
        return None
    ivalue = int(value)
    return ivalue if ivalue != product else None

def _declared_limit(v):
    """模型能力（上下文窗口 / 最大输出）的声明值 → 正整数；没声明就是 ``None``。

    **不猜值**：``0``、负数、``"abc"``、布尔、空串都不是"这个模型有多少窗口"，把它们
    折成 0 或某个默认值，就等于拿一个没人选过的上限去跑真实请求。``None`` 是唯一表示
    "用户没声明"的取值——那时上限由 provider 自己报（``GET /models``），或者由 Harness
    如实拒绝；产品侧绝不替它填一个。
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if v > 0 else None
    if isinstance(v, float):
        return int(v) if v > 0 and v.is_integer() else None
    text = str(v).strip()
    if not text:
        return None
    try:
        number = int(text)
    except ValueError:
        try:
            as_float = float(text)
        except ValueError:
            return None
        if not as_float.is_integer():
            return None
        number = int(as_float)
    return number if number > 0 else None

THINKING_MODES=('auto','enabled','disabled')
REASONING_EFFORTS=('low','high','max')
# N05：Harness 的 `--provider` 认这四个协议（`crates/pet-harness/src/main.rs:398-401` 的
# 映射表：openai→openai_chat、anthropic→anthropic_messages、
# gemini→gemini_generate_content、responses→openai_responses）。顺序即设置页下拉顺序。
# 默认 `openai`：没写这个键的旧配置行为一字不变，且 `.to_dict()` 不落盘默认值，
# 所以旧 `config.json` 的形状也不会多出一个键。
HARNESS_PROTOCOLS=('openai','anthropic','gemini','responses')
# 设置页下拉的显示名（只影响展示；配置里落的始终是左边那个 id）。与
# ``HARNESS_PROTOCOLS`` 同集同序，加协议时两处一起加——显示名缺一项就是一个空选项。
HARNESS_PROTOCOL_LABELS={
    'openai':'OpenAI Chat Completions',
    'anthropic':'Anthropic Messages',
    'gemini':'Google Gemini',
    'responses':'OpenAI Responses',
}
# W10：deepseek 作为**一个可选后端**追加（JSON API 型，与博查/Tavily 同类）。
# 顺序即设置页下拉顺序；既有五个引擎的 id 与顺序一个字节没动。
WEB_SEARCH_ENGINES=('baidu','duckduckgo','bing','bocha','tavily','deepseek')
# 需要 API Key 的搜索引擎（其余为免 Key 的网页抓取）
WEB_SEARCH_KEYED_ENGINES=('bocha','tavily','deepseek')
# ---------------------------------------------------------------- 产品固定值
# 2026-11-30（设置瘦身第一批）：下面两个数曾经是设置项，现在由产品定死。
# "删行"不够——运行时还照旧读旧值就是死开关（用户口径：「只删设置行有啥用勒？」），
# 所以读口就在本模块收口：`from_dict` 不再从配置里取这两个数，两条消费链
# （`pet/chat/web_search.py` 与 Harness 的搜索后端声明）读到的因此永远是同一个值。
# 盘上的旧值不删，也不再被整段写回覆盖：`chat.web_search.max_results` /
# `chat.providers.<id>.temperature` 由两个 `from_dict` 记成 `legacy_*` 字段、`to_dict`
# 原样写回；运行时两处读口都只给产品值。这样"删掉设置行"与"不抹掉用户盘上的数"
# 同时成立——读侧收口，盘侧保留。
#: 单次搜索交给模型的结果条数（不够就再搜一轮，不靠用户调这个数）。
WEB_SEARCH_RESULT_LIMIT=5
#: 对话温度（越高越随机）。用户没有判断依据，产品给最佳值。
CHAT_TEMPERATURE=0.7
#: `ProviderConfig.max_tokens` 的出厂值（旧引擎单次回答的默认长度）。
#:
#: 它**不是**用户偏好，只是 `pet/chat/providers.py` 那条旧链路的请求默认值。Harness 只在
#: 用户真的选过别的数时才把它当 `--max-tokens` 传下去；判据见
#: `ProviderConfig.max_tokens_explicit`。
DEFAULT_MAX_TOKENS=2048

def _choice(v, choices, default):
    v=str(v or '').strip().lower()
    return v if v in choices else default

@dataclass
class WebSearchSettings:
    """联网搜索（全局，所有 provider 共用）。DeepSeek 官方 API 无内置联网，
    由桌宠先调用搜索引擎、再把结果作为上下文交给模型。"""
    enabled: bool=False; engine: str='baidu'; api_key_ref: str='websearch/api'; api_key: str=''; max_results: int=WEB_SEARCH_RESULT_LIMIT; fetch_pages: bool=True
    #: 盘上旧的 `max_results`（产品固定后仍保留原值，不参与任何读取）。
    #: `to_dict` 原样写回它，所以无关保存不会把用户盘上的旧值抹成 5。
    legacy_max_results: int | None=field(default=None, repr=False, compare=False)
    @classmethod
    def from_dict(cls,raw):
        raw=raw if isinstance(raw,dict) else {}
        # `max_results` 不再读配置：产品固定 `WEB_SEARCH_RESULT_LIMIT`（见文件头那一段）。
        # 旧值只记进 `legacy_max_results` 供 `to_dict` 原样写回，运行时读到的永远是产品值。
        key = str(raw.get('api_key','') or '')
        ref = str(raw.get('api_key_ref','') or '').strip()
        if not ref and not key.strip() and 'api_key_ref' not in raw:
            ref = 'websearch/api'
        settings = cls(bool(raw.get('enabled',False)),_choice(raw.get('engine','baidu'),WEB_SEARCH_ENGINES,'baidu'),ref,key,WEB_SEARCH_RESULT_LIMIT,bool(raw.get('fetch_pages',True)))
        settings.legacy_max_results = _legacy_int(raw.get('max_results'), WEB_SEARCH_RESULT_LIMIT)
        return settings
    def to_dict(self,include_secret=True):
        d=asdict(self)
        legacy = d.pop('legacy_max_results', None)
        if legacy is not None:
            d['max_results'] = legacy
        if not include_secret: d.pop('api_key',None)
        return d
    def resolve_api_key(self):
        return resolve_api_key_value(self.api_key_ref, self.api_key)

@dataclass
class ProviderConfig:
    provider_id: str
    name: str='DeepSeek'; base_url: str='https://api.deepseek.com'; chat_path: str='/v1/chat/completions'; model: str='deepseek-v4-flash'; api_key_ref: str=''; api_key: str=''; timeout: float=60.0; temperature: float=CHAT_TEMPERATURE; max_tokens: int=DEFAULT_MAX_TOKENS; vision_model: str=''; vision_same_as_chat: bool=True; vision_base_url: str=''; vision_api_key_ref: str=''; vision_api_key: str=''; verify_ssl: bool=True
    #: 这个服务说的是哪套协议。只用于**决定给 Harness 传哪个 `--provider`**：产品自己的
    #: 对话链路仍按 `chat_path` 走，所以这一项不影响普通 AI 对话。取值见
    #: :data:`HARNESS_PROTOCOLS`；非法值按 `openai` 处理（不猜）。
    protocol: str='openai'
    #: `max_tokens` 是**用户真的设过**的偏好，还是 dataclass 的出厂值 2048？
    #:
    #: 出厂值不是偏好：它是"旧引擎的默认"（`providers.py` 照旧把它发给自己的请求），但它不
    #: 代表用户想要一次答多长。Harness 那条链只在这位为真时把 `max_tokens` 当 `--max-tokens`
    #: 传下去（AUTO-MODEL Task A 之前的"隐形 2048"就是把它一直传下去，用户看不见、答案被
    #: 截在 2048）。
    #:
    #: **判据不能是"盘上有这个键"**：`to_dict()` 写的是整份 dataclass（旧引擎要读这一格），
    #: 任何一次保存都会写下出厂值 2048，再读回来就成了"用户设过"——保存一次长出一次隐形
    #: 上限。2026-12-09 的 DS goal R2 证据就是这么来的：启动 argv 里
    #: `--max-output-tokens 8192` 与 `--max-tokens 2048` 并存（没有任何人设过偏好），
    #: 第 5 个响应在 `completion_tokens=2048` 处 `finish_reason=length`。所以判据是
    #: "键在**且值不同于出厂值**"：只有用户真的选过另一个数才算偏好。
    #: 代价明说：用户若恰好选了 2048（与出厂值同一个数），盘上无法与"没设过"区分，按没设过
    #: 处理——旧引擎行为不变，Harness 用模型自己的额度。
    max_tokens_explicit: bool=False
    # 模型能力的**事实**（不是偏好、也不是成本预算）：`None` = 用户没声明 →
    # 交给 provider 自己报（GET /models）。与 `max_tokens`（用户单次输出的偏好）
    # 是两件事，后者绝不冒充这里的最大输出。
    context_window: int | None=None; max_output_tokens: int | None=None
    # 深度思考：auto=不发送思考参数（沿用服务端默认；DeepSeek V4 默认开启思考）；enabled/disabled=显式开关
    thinking: str='auto'; reasoning_effort: str='high'
    # 运行时注入的联网搜索设置（来自 ChatSettings.web_search，不随 provider 落盘）
    web_search: Any=field(default=None, repr=False, compare=False)
    # 运行时注入的工具循环运行环境（AgentRuntime，来自 chat_agent_* 全局键，不随 provider 落盘）
    agent: Any=field(default=None, repr=False, compare=False)
    # 运行时注入的**备选 provider**（D6 降级；来自 ChatSettings.providers，不随 provider
    # 落盘、不新增偏好键）：主模型超时/限流/临时故障时切过去重试一次。
    fallbacks: Any=field(default=None, repr=False, compare=False)
    # 运行时注入的凭据解析器（`Config.resolve_api_key`）：**只在真的要降级时**才调用，
    # 稳态零开销，也意味着稳态一次都不读系统钥匙串。
    fallback_key: Any=field(default=None, repr=False, compare=False)
    # 运行时注入的**记忆提炼原话**（4.5.0 P0-1，不随 provider 落盘、不新增偏好键）：
    # `ChatService` 的档 B 提炼本来从"本轮最后一条纯文本 user 消息"里取输入，而助手面板
    # 喂给模型的那段 `request_text` 是**用户原话 + 附件正文**的拼接体——附件里的文件内容
    # 因此被当成"用户说过的话"提炼进记忆。装配侧（`assistant.turn.prepare_turn`）把
    # 用户**看得见的那句话**显式注入这里，提炼就再也不用反推请求正文。
    # `None`（默认）= 没有注入 → `ChatService` 逐字节沿用旧的"扫描最后一条文本用户消息"
    # 逻辑，所以普通 AI 对话与角色扮演的行为一个字都不变。空串是有意义的取值：
    # "这一轮用户什么都没打"→ 不提炼（不拿合成出来的「请查看附件」当用户原话）。
    memory_extract_text: Any=field(default=None, repr=False, compare=False)
    #: 盘上旧的 `temperature`（2026-11-30 起是产品固定值，运行时只读 `CHAT_TEMPERATURE`）。
    #: `to_dict` 原样写回它，所以无关保存不会把用户盘上的旧值抹成 0.7。
    legacy_temperature: float | None=field(default=None, repr=False, compare=False)
    @classmethod
    def from_dict(cls,pid,raw):
        inline_key = str(raw.get('api_key', '') or '')
        api_ref = str(raw.get('api_key_ref', '') or '').strip()
        if not api_ref and not inline_key.strip() and 'api_key_ref' not in raw:
            api_ref = f'provider/{pid}'
        c = cls(str(pid), str(raw.get('name', pid)), str(raw.get('base_url', 'https://api.deepseek.com')), str(raw.get('chat_path', '/v1/chat/completions')), str(raw.get('model', 'deepseek-v4-flash')), api_ref, inline_key, _safe_float(raw.get('timeout', 60), 60.0, lo=1.), CHAT_TEMPERATURE, _safe_int(raw.get('max_tokens', DEFAULT_MAX_TOKENS), DEFAULT_MAX_TOKENS, lo=1), verify_ssl=bool(raw.get('verify_ssl', True)))
        c.vision_model=str(raw.get('vision_model','')); c.vision_same_as_chat=bool(raw.get('vision_same_as_chat',True))
        c.vision_base_url=str(raw.get('vision_base_url','')); c.vision_api_key_ref=str(raw.get('vision_api_key_ref','')); c.vision_api_key=str(raw.get('vision_api_key',''))
        # `max_tokens` 有没有被用户设过：键在**且值不同于出厂值**才算偏好。出厂值会被
        # `to_dict()` 写进盘（旧引擎的请求体读这一格），只看"键在"会把每一次保存都读成
        # "用户设过"，长出隐形 2048（见 `max_tokens_explicit` 的说明）。
        c.max_tokens_explicit = (
            raw.get('max_tokens') is not None
            and int(c.max_tokens) != DEFAULT_MAX_TOKENS
        )
        # 模型能力：缺省/非法一律不改写成默认值（``None`` 就是"没声明"）。
        c.context_window=_declared_limit(raw.get('context_window')); c.max_output_tokens=_declared_limit(raw.get('max_output_tokens'))
        c.thinking=_choice(raw.get('thinking','auto'),THINKING_MODES,'auto'); c.reasoning_effort=_choice(raw.get('reasoning_effort','high'),REASONING_EFFORTS,'high')
        # N05：协议缺省按 openai；非法值也按 openai（不猜成 anthropic 之类——猜错会让
        # 一整轮请求发到不认这套协议的端点上）。
        c.protocol=_choice(raw.get('protocol','openai'),HARNESS_PROTOCOLS,'openai')
        c.legacy_temperature = _legacy_float(raw.get('temperature'), CHAT_TEMPERATURE)
        return c
    def to_dict(self,include_secret=True):
        d=asdict(self); d.pop('provider_id',None); d.pop('web_search',None); d.pop('agent',None)
        # 运行时注入的面绝不落盘：旧配置文件的形状一个字都不变
        d.pop('fallbacks',None); d.pop('fallback_key',None); d.pop('memory_extract_text',None)
        # 旧温度原样写回（运行时已在 `from_dict` 收口为产品值）：删设置行不等于抹掉盘上的数。
        legacy_temperature = d.pop('legacy_temperature', None)
        if legacy_temperature is not None:
            d['temperature'] = legacy_temperature
        # "这个偏好是用户设的吗"只是运行时判据，不落盘：旧配置文件的形状一个字都不变。
        d.pop('max_tokens_explicit',None)
        # 没声明的模型能力同样不落盘：没填过这两项的用户，配置文件不多出 null 键。
        for key in ('context_window','max_output_tokens'):
            if d.get(key) is None: d.pop(key,None)
        # 默认协议同样不落盘：没选过协议的用户，配置文件不多出一个 "protocol": "openai"。
        if d.get('protocol') == 'openai': d.pop('protocol',None)
        if not include_secret: d.pop('api_key',None); d.pop('vision_api_key',None)
        return d

def legacy_numeric_settings(raw) -> tuple[tuple[str, str, object, object], ...]:
    """盘上仍在、但已不再影响普通对话的旧数值（一次性提示与诊断用）。

    返回 ``(kind, label, disk_value, product_value)``：``kind`` 是 ``"temperature"`` 或
    ``"max_results"``；``label`` 是 provider 显示名（搜索那条为空串）。只读原始配置，
    不构造运行对象，也不把旧值当成任何行为的输入。
    """
    chat = raw if isinstance(raw, dict) else {}
    out: list[tuple[str, str, object, object]] = []
    providers = chat.get("providers")
    if isinstance(providers, dict):
        for pid, provider in providers.items():
            if not isinstance(provider, dict):
                continue
            value = _legacy_float(provider.get("temperature"), CHAT_TEMPERATURE)
            if value is not None:
                out.append(("temperature", str(provider.get("name") or pid), value,
                            CHAT_TEMPERATURE))
    web = chat.get("web_search")
    if isinstance(web, dict):
        value = _legacy_int(web.get("max_results"), WEB_SEARCH_RESULT_LIMIT)
        if value is not None:
            out.append(("max_results", "", value, WEB_SEARCH_RESULT_LIMIT))
    return tuple(out)


@dataclass
class ChatSettings:
    enabled: bool=True; active_provider: str='openai-main'; default_system_prompt: str='你是一只可爱的桌面宠物，请用自然、友善的中文和用户交流。'; history_message_limit: int=40; history_char_limit: int=24000; providers: dict[str,ProviderConfig]=field(default_factory=dict); web_search: WebSearchSettings=field(default_factory=WebSearchSettings)
    def __post_init__(self): self.attach_runtime()
    def attach_runtime(self):
        """把全局联网设置挂到每个 provider 上，调用点拿 active_config 即可带上。"""
        for p in self.providers.values(): p.web_search=self.web_search
    @classmethod
    def defaults(cls):
        p=ProviderConfig('openai-main'); return cls(providers={p.provider_id:p})
    @classmethod
    def from_dict(cls,raw):
        raw=raw if isinstance(raw,dict) else {}; d=cls.defaults(); pr=raw.get('providers') if isinstance(raw.get('providers'),dict) else {}
        providers={str(k):ProviderConfig.from_dict(k,v) for k,v in pr.items() if isinstance(v,dict)} or d.providers
        active=str(raw.get('active_provider',next(iter(providers)))); active=active if active in providers else next(iter(providers))
        return cls(bool(raw.get('enabled',True)),active,str(raw.get('default_system_prompt',d.default_system_prompt)),_safe_int(raw.get('history_message_limit',40),40,lo=1),_safe_int(raw.get('history_char_limit',24000),24000,lo=100),providers,WebSearchSettings.from_dict(raw.get('web_search')))
    def to_dict(self,include_secrets=True):
        return {'enabled':self.enabled,'active_provider':self.active_provider,'default_system_prompt':self.default_system_prompt,'history_message_limit':self.history_message_limit,'history_char_limit':self.history_char_limit,'providers':{k:v.to_dict(include_secrets) for k,v in self.providers.items()},'web_search':self.web_search.to_dict(include_secrets)}
    @property
    def active_config(self):
        p=self.providers[self.active_provider]; p.web_search=self.web_search
        # D6：备选从**既有** providers 表派生（不新增键），运行时挂在配置上。
        p.fallbacks=self.fallback_candidates(p.provider_id)
        return p

    def fallback_candidates(self, provider_id=''):
        """→ 配置里**真的可以切过去**的备选 provider（D6 降级链）。

        判据只有三条，全部来自既有字段：不是自己、模型名非空、地址非空——也就是说
        "用户在这个 App 里已经填好了一家能用的服务"。**不读凭据**（`SecretStore` 是
        系统钥匙串，按 provider 逐个读会拖慢每回合的装配；需要 key 的备选如果真的没配，
        它会以 401 失败并如实报错）。

        同一份 (base_url, model) 的重复条目跳过：那等于"再切一次还是同一个模型"。
        顺序就是 `providers` 的插入顺序（用户在设置页看到的顺序）。
        """
        active=str(provider_id or self.active_provider or '')
        current=self.providers.get(active)
        seen={(str(getattr(current,'base_url','') or ''),str(getattr(current,'model','') or ''))}
        out=[]
        for key,provider in self.providers.items():
            if key==active: continue
            model=str(provider.model or '').strip(); base=str(provider.base_url or '').strip()
            if not model or not base: continue
            token=(base,model)
            if token in seen: continue
            seen.add(token)
            out.append(provider)
        return out

@dataclass
class ChatMessage:
    role: str; content: str; created_at: str=field(default_factory=utc_now); message_id: str=field(default_factory=lambda:uuid.uuid4().hex)
    # 仅供界面回显的思考过程 / 联网检索进度；不进模型上下文（PromptBuilder 只取 content）
    reasoning: str=''; activity: list[str]=field(default_factory=list)
    # 消息撤回 R2b：这条消息属于会话的哪条分支（`pet/assistant/session_branches.py`）。
    # 空 = 默认分支（`branch:main`）——**也就是"这个会话从没 fork 过"**，所以旧会话文件
    # 一个字节都不变（空值不落盘），旧版本读到带该键的新文件也只会忽略它。
    branch_id: str=''
    #: 本地命令消息（`/remember`、`/help` …）的统一归属；空串 = 普通会话消息。
    #: 持久化在消息上，供界面样式、重试跳过与提示词历史过滤共用；空值不落盘。
    origin: str=''
    def to_dict(self):
        d=asdict(self)
        # 空值不落盘：旧会话文件格式不变，旧版本读到新文件也只会忽略这三个键
        if not d['reasoning']: d.pop('reasoning')
        if not d['activity']: d.pop('activity')
        if not d['branch_id']: d.pop('branch_id')
        if not d['origin']: d.pop('origin')
        return d
    @classmethod
    def from_dict(cls,raw):
        activity=raw.get('activity')
        activity=[str(x) for x in activity] if isinstance(activity,list) else []
        return cls(str(raw.get('role','user')),str(raw.get('content','')),str(raw.get('created_at',utc_now())),str(raw.get('message_id',uuid.uuid4().hex)),str(raw.get('reasoning') or ''),activity,str(raw.get('branch_id') or ''),str(raw.get('origin') or ''))

@dataclass
class ChatSession:
    session_id: str; character_id: str; provider_id: str; system_prompt: str; messages: list[ChatMessage]=field(default_factory=list); created_at: str=field(default_factory=utc_now); updated_at: str=field(default_factory=utc_now); custom_title: str=''; pinned: bool=False
    # 滚动摘要：{"text": str, "covered": [message_id, ...], "updated_at": iso}，
    # 扮演会话另带 scene_rev / scene_anchor（写出它时是哪一场戏，见 chat/compaction.py）。
    # 只影响发送侧（PromptBuilder 的 history/summary 注入），messages 原文不动。
    # covered = "这些消息别再发了"，**不是**"摘要正文描述过它们"：换场后 anchor 之前的
    # 旧场消息也会进 covered（旧场退出本场上下文的有意取舍）。
    summary: dict=field(default_factory=dict)
    # 扮演状态（4.5.0 P2-1，设计稿 docs/ROLEPLAY-STATE-DESIGN-2026-10-24.md §3）：
    # 与 summary 平级的会话级运行时状态，由 pet/chat/roleplay_state.py 的纯函数清洗，
    # 由 PromptBuilder.build_messages 注入 system（场景卡之后、记忆之前）。
    # 空 dict 不落盘（旧会话文件格式不变）；读了畸形/未知版本/超限一律降级为空。
    roleplay: dict=field(default_factory=dict)
    # 助手会话所属的工作区路径（空串不落盘，旧会话文件格式不变）。
    workspace: str=''
    @classmethod
    def create(cls,character_id,provider_id,system_prompt,workspace=''): return cls(uuid.uuid4().hex,character_id,provider_id,system_prompt,workspace=str(workspace or ''))
    def to_dict(self):
        d={'session_id':self.session_id,'character_id':self.character_id,'provider_id':self.provider_id,'system_prompt':self.system_prompt,'created_at':self.created_at,'updated_at':self.updated_at,'title':self.custom_title,'pinned':self.pinned,'messages':[m.to_dict() for m in self.messages]}
        # 空摘要不落盘：旧库文件不会因为一次保存多出空 summary 对象。
        if self.summary: d['summary']=self.summary
        # 空状态同样不落盘。写入侧不在这里清洗：状态只由 roleplay_state 的
        # next_state / merge_extraction 产出（都已归一），这里的唯一职责是
        # 「空即不写」，好让旧版本读到的新文件与它自己写的一模一样。
        if self.roleplay: d['roleplay']=self.roleplay
        if self.workspace: d['workspace']=self.workspace
        return d
    @classmethod
    def from_dict(cls,raw):
        summary=raw.get('summary')
        # 容错：无 summary / 不是对象 / covered 不是列表 → 空 dict，绝不抛。
        # 合法形状原样保留（只做浅拷贝，避免调用方改到原始解析对象）。
        summary=dict(summary) if isinstance(summary,dict) and isinstance(summary.get('covered'),list) else {}
        # 扮演状态：未知键忽略、畸形/未知版本/超限/凭据形态 → 空（绝不抛）。
        # 旧会话没有这个键 → 空，发送侧因此逐字节回到旧行为。
        roleplay=clean_state(raw.get('roleplay'))
        return cls(str(raw['session_id']),str(raw['character_id']),str(raw.get('provider_id','')),str(raw.get('system_prompt','')),[ChatMessage.from_dict(x) for x in raw.get('messages',[]) if isinstance(x,dict)],str(raw.get('created_at',utc_now())),str(raw.get('updated_at',utc_now())),str(raw.get('title',raw.get('custom_title',''))),bool(raw.get('pinned',False)),summary,roleplay,str(raw.get('workspace') or ''))

    @property
    def title(self):
        """Upstream-compatible alias while modern UI keeps custom_title."""
        return self.custom_title

    @title.setter
    def title(self, value):
        self.custom_title = str(value or '')

from ..secret_store import SecretStore


class CredentialStoreUnavailable(RuntimeError):
    """配置只给了 api_key_ref（没有明文 api_key），而系统凭据存储不可用。"""


def credential_store_state(store) -> str:
    try:
        return str(getattr(store, "state", "") or "").strip()
    except Exception:  # noqa: BLE001 - 探测失败本身就是"不可用"
        return ""


def credential_store_usable(store) -> bool:
    try:
        available = getattr(store, "available", None)
    except Exception:  # noqa: BLE001 - 探测失败按不可用处理
        available = False
    if callable(available):
        try:
            available = available()
        except Exception:  # noqa: BLE001
            available = False
    if isinstance(available, bool):
        return available
    if credential_store_state(store) in {"absent", "fail", "null"}:
        return False
    return True


def credential_store_unavailable_message(state: str = "") -> str:
    detail = f"（后端状态：{state}）" if state else ""
    return (
        f"凭据存储不可用{detail}：这份配置只提供了 api_key_ref，没有可用的明文 api_key；"
        "请在设置页重新填写 API Key，或修复系统凭据存储。"
    )


def resolve_api_key_value(reference, inline="", *, store_factory=None) -> str:
    ref = str(reference or "").strip()
    plaintext = str(inline or "")
    if not ref:
        return plaintext
    store = (store_factory or SecretStore)()
    if not credential_store_usable(store):
        if plaintext.strip():
            return plaintext
        raise CredentialStoreUnavailable(
            credential_store_unavailable_message(credential_store_state(store)))
    return str(store.get(ref) or plaintext)


def resolve_api_key_call(resolver, *args) -> tuple[str, str]:
    """GUI/旧聊天路径的凭据解析：返回 ``(key, error)``，后端不可用时不抛异常。"""
    try:
        return str(resolver(*args) or ""), ""
    except CredentialStoreUnavailable as exc:
        return "", str(exc)


def resolve_provider_key_soft(config, provider) -> str:
    """解析 provider.api_key；凭据后端不可用时置空并返回可恢复原因（""=成功）。"""
    key, problem = resolve_api_key_call(config.resolve_api_key, provider)
    provider.api_key = "" if problem else key
    return problem


def resolve_look_provider(config, provider, owner) -> bool:
    """识屏 provider 凭据准备：后端不可用时收口忙态、冒泡原因并返回 False。"""
    problem = resolve_provider_key_soft(config, provider)
    if not problem:
        return True
    owner._look_busy = False
    bubble = getattr(owner, "_look_bubble", None) or owner.show_bubble
    bubble(problem, 6000)
    return False
