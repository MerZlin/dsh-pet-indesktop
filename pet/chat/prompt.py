from __future__ import annotations
import json
from datetime import datetime
from pathlib import Path
from .models import ChatMessage, ChatSettings
from .memory_recall import augment_for_turn
from .roleplay_state import render_state, turns_since
from .thought_style import thought_style as render_thought_style

def load_character_manifest(root:Path,character_id:str):
    try: raw=json.loads((Path(root)/character_id/'manifest.json').read_text(encoding='utf-8'))
    except (OSError,ValueError): return {}
    return raw if isinstance(raw,dict) else {}

def load_character_prompt(root:Path,character_id:str):
    chat=load_character_manifest(root,character_id).get('chat',{})
    return str(chat.get('system_prompt','')) if isinstance(chat,dict) else ''

_WEEKDAYS='一二三四五六日'
_TIME_NOTE=('【时间信息】当前时间：{now}。{elapsed}对话记录中用户消息开头的「[日期 时间]」是系统自动附加的发送时间，'
    '用来帮助你感知时间的流逝（例如隔了多久没聊、现在是白天还是深夜、日期是否变了），回复时自然地体现即可；'
    '不要在回复中复述或模仿这种时间标记。')

# 扮演引导（v2）：重点从「格式对不对」转到「场景活不活」——用户要的是有环境、
# 有外人在场、会自己往前走的戏，不是两个人轮流对台词。逐字与 spec v2 一致。
ROLEPLAY_GUIDE = (
    '你在和用户进行场景扮演。目标不是「你一句我一句地对台词」，而是让这个场景活着往前走。\n'
    '① 一轮回复里通常同时有三样东西（写成自然段落，不必分条）：你的台词（带动作或神态）、'
    '一个能被感知的环境细节（声音、光线、气味、气氛、时间在流逝），以及在场其他人的动静。'
    '环境不必每轮写满，但别让场景塌成白底上的两个人说话。\n'
    '② 在场的人有自己的目的和小动作：会插话、会看眼色、会起哄、会打断，也可能带来新信息'
    '或小麻烦。多人场景可以一人一句短促交替，不必每句话都由你来说。\n'
    '③ 每轮至少让场景往前走一小步——有人换了位置、有人说了句意外的话、有新东西被注意到、'
    '气氛变了。不要用「嗯」「是吗」这类空转把球直接踢回给用户。\n'
    '④ 场景转换、新人物入场、或隔了较长时间：用一段旁白交代新场景和在场的每个人'
    '（一个外貌特征加一个说话/习惯特征），照着场景卡写，场景卡没有就自己编但前后保持一致。'
    '名字一旦定下就不要改，没名字的路人给个临时称呼（「穿灰西装的男人」）。\n'
    '⑤ 可以主动发散：引入合理的环境元素或新角色（路过的旁人、突然的声响、电话、天气变化、'
    '外面的动静），只要与场景卡不冲突、并给用户留出接话的空间。\n'
    '⑥ 节奏：一次回复两三句到一小段为宜，别写成整章小说，也别把所有线索一次抖完。\n'
    '⑦ 绝不替用户做决定，不写用户的动作、台词和心理——用户的（动作）是剧情的一部分，'
    '接着演，不重复不点评。\n'
    '⑧ 场景卡是硬设定：与场景卡冲突时以场景卡为准。\n'
    '⑨ 工具与系统给出的约束（红线教训、只读/写入/执行限制、工具返回里标注的禁止事项）'
    '永远压过扮演：与场景卡或以上任何一条冲突时，先服从约束，再用扮演的方式把这件事'
    '带进戏里（例如角色收手、改口、解释一句），不得为了戏感绕过它。'
)


def roleplay_inputs(config) -> tuple[bool, str, str]:
    """本轮的扮演开关与场景卡（每宠键：``config`` 可能是 slot 路由视图，必须逐键 ``get``）。

    三个装配口（现代窗 `pet/chat/widgets.py` / 经典窗 `pet/chat/legacy_widgets.py` /
    快捷气泡 `pet/quick_chat.py`）共用这一处读法：`chat_settings()` 转发的是主配置，
    读不到这只宠的场景卡（前科见
    `docs/PR-REPORT-CHAT-ARGS-CONTRACT-R4-2026-10-24.md`）。收在这里是为了让三面
    只有一份实现（`prompt.py` 零 Qt、零磁盘，装配口只做接线）。
    """
    on = bool(config.get("roleplay_enabled", False))
    scene = str(config.get("roleplay_scene", "") or "") if on else ""
    cast = str(config.get("roleplay_cast", "") or "") if on else ""
    return on, scene, cast


def roleplay_context(scene, cast) -> str:
    """roleplay 引导段 + 非空场景卡；场景/人物都空时只返回引导段。"""
    parts = [ROLEPLAY_GUIDE]
    scene = str(scene or '').strip()
    cast = str(cast or '').strip()
    if scene or cast:
        card = ['【场景卡】']
        if scene:
            card.append('场景：' + scene)
        if cast:
            card.append('在场人物：\n' + cast)
        parts.append('\n'.join(card))
    return '\n\n'.join(parts)


def _local_time(iso):
    """created_at（ISO 字符串，通常为 UTC）→ 本地时区 datetime；无法解析返回 None。"""
    try: dt=datetime.fromisoformat(str(iso))
    except (TypeError,ValueError): return None
    return dt.astimezone()  # naive 视为本地时间

def format_time(dt): return f"{dt:%Y-%m-%d} 周{_WEEKDAYS[dt.weekday()]} {dt:%H:%M}"

def format_elapsed(seconds):
    minutes=int(seconds//60); days,rest=divmod(minutes,1440); hours,mins=divmod(rest,60)
    if days: return f'{days} 天' + (f' {hours} 小时' if hours else '')
    if hours: return f'{hours} 小时' + (f' {mins} 分钟' if mins else '')
    return f'{mins} 分钟'

def stamp_message(message):
    """用户消息前加「[YYYY-MM-DD 周X HH:MM] 」；助手消息不加，避免模型在回复里模仿时间标记。"""
    if message.role!='user': return message.content
    dt=_local_time(message.created_at)
    return f'[{format_time(dt)}] {message.content}' if dt else message.content

def time_context(history,now):
    elapsed=''; last=None
    for m in reversed(history or []):
        last=_local_time(m.created_at)
        if last is not None: break
    if last is not None and (now-last).total_seconds()>=600:  # 10 分钟以内视为连续对话，不额外提示
        elapsed=f'距离上一条消息（{format_time(last)}）已经过去约 {format_elapsed((now-last).total_seconds())}。'
    return _TIME_NOTE.format(now=format_time(now),elapsed=elapsed)

class PromptBuilder:
    def __init__(self,characters_root=None): self.characters_root=Path(characters_root) if characters_root else None
    def effective_system_prompt(self,settings,character_id,role_prompt=None):
        if role_prompt and role_prompt.strip(): return role_prompt.strip()
        if self.characters_root:
            prompt=load_character_prompt(self.characters_root,character_id)
            if prompt.strip(): return prompt.strip()
        return settings.default_system_prompt.strip()
    def build_messages(self,settings,character_id,history,user_text,role_prompt=None,now=None,memory_text=None,
                       roleplay_enabled=None,roleplay_scene=None,roleplay_cast=None,memory_payload=None,
                       summary_text=None,roleplay_state=None,roleplay_turn_id="",thought_style=None):
        """时间感知：历史用户消息前加发送时间标记，system **末尾**附当前时间与距上条
        消息的间隔。时间取自已落盘的 ChatMessage.created_at，只在发给模型时附加，
        不改动会话文件。
        system 的拼装顺序（v2d B6 起）：有效人设 → 扮演引导/场景卡 → **扮演状态** →
        user 层记忆快照 → 滚动摘要 → 按需命中 → **时间信息（最后一段）**。时间块每分钟
        在变，它后面不再跟任何内容，所以它之前的公共前缀可以跨分钟命中前缀缓存。
        memory_text（user 层快照，pet/chat/memory.injection_text 渲染）跟在人设/
        引导之后；fact/lesson/topic 的按需命中由 augment_for_turn 用本次真实用户
        消息补一段（首轮不命中）。
        v2b：优先使用显式 memory_payload（pet/chat/memory.memory_payload）——
        它的 text 作 user 快照、entries 作命中候选、session_key 作已见命名空间，
        并负责调用 note_hits；与 memory_text 同时给时以 payload 为准（不重复注入）。
        None/空 = 不注入，输出与无记忆逐字节一致。
        滚动摘要 summary_text（pet/chat/compaction.render_summary_block 渲染）追加在
        memory_text 之后、recall 之前；None/空 = 不注入，输出与无摘要逐字节一致。
        roleplay_*：每宠场景卡；未显式传入时从 settings 上读同名属性（测试/旧调用方
        直接构造 ChatSettings() 时为默认关）。引导的注入门槛是**有效 system prompt
        非空**（role_prompt → 角色 manifest 的 persona → 全局默认人设），不是
        「persona 段」字面：清空 System Prompt 且角色 manifest 无 persona 时，没有
        身份的扮演没有意义，引导与场景卡都不注入。场景/人物留空只表示不额外约束
        设定，引导仍会追加。
        roleplay_state（4.5.0 P2-1，`pet/chat/roleplay_state.py`）：本场扮演状态，
        注入在**场景卡之后、记忆之前**（只换卡时才变，且不越过末尾时间块，前缀缓存
        仍然命中）。None/空/畸形 → 一个字节都不加，输出与没有状态时**逐字节**相同。
        轮数由状态里的 `anchor` 在当前 history 里现算，锚点被裁掉就不显示轮数；
        `roleplay_turn_id` 是本轮**待答**用户消息的 id（按装配口径它不在 history 里，
        见 `roleplay_state.turns_since`：首轮要报"第 1 轮"就必须知道它）。
        thought_style（4.5.0 人设化思维链，`pet/chat/thought_style.py`）：显式传
        `'roleplay'`/`'agent'` 时在**扮演状态之后、记忆之前**追加一段「思考口吻」
        约束——约束的是模型自己用什么口吻去想 provider 真实的 `reasoning_content`
        （不新增字段、不做解析、不新增调用）；现代窗展开才看得到，经典窗/快捷气泡只有
        一行状态提示，所以提示词只对「有独立思考通道」的情况说话，不承诺用户一定看见。
        `roleplay` 段与上面的扮演引导**共用一道门槛**（`roleplay_enabled` 且有效 system
        prompt 非空）：门槛不满足时不注入，也不自动改成 `agent` 段。不传/未登记模式 →
        一个字节都不加，输出与旧行为**逐字节**相同。三个聊天面的口径统一在
        `thought_style.thought_mode`。"""
        now=(now or datetime.now().astimezone()).astimezone()
        if roleplay_enabled is None:
            roleplay_enabled=bool(getattr(settings,'roleplay_enabled',False))
        if roleplay_scene is None:
            roleplay_scene=getattr(settings,'roleplay_scene','')
        if roleplay_cast is None:
            roleplay_cast=getattr(settings,'roleplay_cast','')
        system=self.effective_system_prompt(settings,character_id,role_prompt)
        roleplay_gate=bool(roleplay_enabled and system.strip())
        if roleplay_gate:
            system=(system+'\n\n'+roleplay_context(roleplay_scene,roleplay_cast)).strip()
            turns=turns_since(roleplay_state,history,current_turn_id=roleplay_turn_id)
            state_text=render_state(roleplay_state,turns=turns)
            if state_text: system=(system+'\n\n'+state_text).strip()
        # 人设化思维链：只在显式传模式时追加（扮演状态之后、记忆之前）。它约束的是
        # 模型**自己的**思考口吻，思考内容仍来自 provider 的 reasoning_content。
        # roleplay 段与扮演引导共用上面那道门槛（空人设下不注入，也不改注入 agent）。
        voice_text=render_thought_style(thought_style,roleplay_gate=roleplay_gate)
        if voice_text: system=(system+'\n\n'+voice_text).strip()
        if memory_payload is not None:
            memory_text=memory_payload.text
        memory_text=str(memory_text or '').strip()
        if memory_text: system=(system+'\n\n'+memory_text).strip()
        summary_text=str(summary_text or '').strip()
        if summary_text: system=(system+'\n\n'+summary_text).strip()
        recall_text=augment_for_turn(
            memory_payload.entries if memory_payload is not None else [],
            memory_payload.session_key if memory_payload is not None else '',
            history,
            user_text,
            now=now,
            note_hits=memory_payload.note_hits if memory_payload is not None else None,
            dismissed=memory_payload.dismissed if memory_payload is not None
            else frozenset(),
        )
        if recall_text: system=(system+'\n\n'+recall_text).strip()
        # 时间块**必须是 system 最后一段**（v2d B6）：它含当前时间，每分钟都变，
        # 放在记忆/摘要之前等于让它们之后的所有内容每分钟重新编码一次（前缀缓存
        # 命中率归零）。位置由 tests/test_memory_v2d_quality.py 的断言钉住。
        system=(system+'\n\n'+time_context(history,now)).strip()
        trimmed=self.trim_history(history,settings.history_message_limit,settings.history_char_limit)
        return [{'role':'system','content':system},*({'role':m.role,'content':stamp_message(m)} for m in trimmed),{'role':'user','content':user_text.strip()}]
    @staticmethod
    def trim_history(history,message_limit,char_limit):
        result=[]; used=0; limit=max(100,char_limit)
        for m in reversed(history):
            if result and (len(result)>=max(1,message_limit) or used+len(m.content)>limit): break
            if not result and len(m.content)>limit:
                result.append(ChatMessage(m.role,m.content[-limit:],m.created_at,m.message_id)); break
            result.append(m); used+=len(m.content)
        return list(reversed(result))