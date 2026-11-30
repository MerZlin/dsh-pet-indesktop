# -*- coding: utf-8 -*-
"""看看屏幕：截屏 → 内存 JPEG → 发给视觉模型 → 返回人设口吻的回应。

隐私约定：截图只在内存中处理，全程不落盘，
除用户自己配置的聊天 API 外不发送到任何地方。
"""

from __future__ import annotations

import ctypes
import json
import logging
import time
import urllib.error
import urllib.request
from pathlib import Path

# 缩放/编码/base64 组包的唯一实现（零重量级依赖，见其模块 docstring）。
from . import desktop_facts, platform_facts
from . import vision_payload

# 注意：不在此处顶层 import PIL —— Image/ImageGrab 只在截屏路径
# （capture_window_rect / capture_screen_image）用到，而本模块随 pet.window
# 顶层导入常驻进程；PIL 顶层导入会让它在启动期常驻数 MB。用到的地方在
# 函数内延迟导入（PIL 进入 sys.modules 后重复 import 代价可忽略）——缩放那一步
# 的懒导入现在在 vision_payload.scale_pil_image 里。
#
# 同样不在此处顶层 import pet.chat —— 无 Chat 变体打包时排除 pet.chat，
# 顶层导入会导致 pet_entry_no_chat.py 启动即 ModuleNotFoundError。
# 需要的地方在 ask_about_screen 内延迟导入。

log = logging.getLogger('dsh-pet-standalone')

MAX_EDGE = 768        # 缩到最长边 768px：够看懂屏幕，token 又不贵
JPEG_QUALITY = 70
DEFAULT_VISION_MODEL = 'deepseek-v4-flash-vision-exp'


class VisionError(RuntimeError):
    pass


def resolve_vision_model(p) -> str:
    """推导视觉模型：取消「同聊天模型」且手填了就用filled值；
    否则按聊天模型推导——本身多模态的直接用，ds 文本模型映射到预览版视觉模型。"""
    if not p.vision_same_as_chat and p.vision_model.strip():
        return p.vision_model.strip()
    m = (p.model or '').strip()
    low = m.lower()
    if 'vision' in low:
        return m
    if low.endswith('deepseek-v4-flash'):
        return m + '-vision-exp'
    if low.startswith('deepseek'):
        return DEFAULT_VISION_MODEL
    return m  # kimi 等本身多模态的模型直接用聊天模型


def capture_window_rect(rect: tuple[int, int, int, int] | None) -> Any:
    """抓取指定窗口区域（rect: (x, y, w, h) 屏幕全局坐标）。
    仅允许在后台 worker 线程调用！
    针对多屏负坐标：抓取全屏后按虚拟屏幕原点平移裁剪。
    """
    from PIL import ImageGrab  # 懒导入：PIL 不随模块加载常驻（见模块头注释）
    if not rect or rect[2] <= 0 or rect[3] <= 0:
        return None
    try:
        vx, vy = 0, 0
        if platform_facts.is_windows():
            # SM_XVIRTUALSCREEN = 76, SM_YVIRTUALSCREEN = 77
            user32 = ctypes.windll.user32
            vx = user32.GetSystemMetrics(76)
            vy = user32.GetSystemMetrics(77)

        # 抓取所有屏幕形成的虚拟大画布
        all_screen_img = ImageGrab.grab(all_screens=True)
        # 将屏幕全局坐标转换为相对于虚拟屏幕左上角 (vx, vy) 的局部像素坐标
        rx, ry, rw, rh = rect
        crop_left = rx - vx
        crop_top = ry - vy
        crop_right = crop_left + rw
        crop_bottom = crop_top + rh

        # 边界裁剪防越界
        im_w, im_h = all_screen_img.size
        crop_left = max(0, min(im_w, crop_left))
        crop_top = max(0, min(im_h, crop_top))
        crop_right = max(crop_left, min(im_w, crop_right))
        crop_bottom = max(crop_top, min(im_h, crop_bottom))

        if crop_right - crop_left <= 0 or crop_bottom - crop_top <= 0:
            return None

        return all_screen_img.crop((crop_left, crop_top, crop_right, crop_bottom))
    except Exception:
        return None


def capture_screen_image():
    """抓一张全屏图（**原分辨率**，PIL ``Image``）。"""
    from PIL import ImageGrab  # 懒导入：PIL 不随模块加载常驻（见模块头注释）

    return ImageGrab.grab(all_screens=True)


def screen_jpeg(image) -> bytes:
    """原分辨率图 → 缩到最长边 MAX_EDGE 的 JPEG bytes（内存，全程不落盘）。"""
    return vision_payload.encode_pil_jpeg(
        vision_payload.scale_pil_image(image, MAX_EDGE), JPEG_QUALITY)


def capture_screen_bytes() -> bytes:
    """截全屏（含多显示器）→ 缩到最长边 MAX_EDGE → 内存 JPEG bytes，全程不落盘。"""
    return screen_jpeg(capture_screen_image())


def look_at_screen_reply(provider, system_prompt: str, pet_name: str = ""):
    """「看看屏幕」的一次完整取景：抓屏 → 视觉模型。

    返回 ``(答复, 前台窗口信息)``。两个 worker（``PetWindow`` 与
    ``OverlayShell``）都只调这一处：抓哪张图、怎么归一化、模型请求怎么拼，
    只有一份实现。
    """
    image = capture_screen_image()
    shot = screen_jpeg(image)
    app_info = desktop_facts.foreground_app_info()
    reply = ask_about_screen(shot, app_info, system_prompt, provider, pet_name=pet_name)
    return reply, app_info


def _safe_detail(raw: str) -> str:
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get('error'), dict):
            return str(data['error'].get('message', 'Provider 请求失败'))
    except Exception:
        pass
    return ' '.join(raw.split())[:300] or 'Provider 请求失败'


def _post_vision_request(
    jpeg_bytes: bytes,
    app_info: str,
    system_prompt: str,
    p,
    memory_context: str = "",
    consume_budget: Any = None,
    pet_name: str = "",
    user_text: str | None = None,
    messages_override: list | None = None,
) -> str:
    """把 JPEG 二进制数据 + 前台窗口信息发给视觉模型，返回人设口吻的回应（非流式）。
    核心内部函数：主动识屏与现有看看屏幕统一复用此函数。

    ``user_text`` 给定时**整段取代**默认那套用户文本（含前台窗口元数据与
    "截图里的桌宠就是你自己"的身份提示）：默认文本是给**整屏**看的陪伴式反应，
    而「截图问答」发的是主人框选出的一小块，问的是"这里是什么"——两句话术不同题。
    缺省 None 时逐字保持原行为。

    ``messages_override`` 给定时**整条 messages 由调用方提供**（截图问答的多轮
    对话浮窗用：首条用户消息带图、后续轮次带历史）。此时 ``jpeg_bytes`` 可为空
    字节串、``app_info``/``user_text``/``memory_context``/``pet_name`` 不再参与
    组包；端点解析、Key 纪律、重试、解析全部共用同一条路径。

    consume_budget: 可选，每次真实 HTTP 请求前被调用（主动识屏用于按真实请求
    次数消耗每日预算，避免一次触发多次重试却只记一次）。返回 False 表示预算
    已耗尽，函数直接抛出 VisionError 停止后续重试。
    pet_name: 可选，桌宠角色显示名；用于在 user 文本里追加自我识别提示，
    让模型认出截图角落里的桌宠就是自己，而不是陌生程序。"""
    # 延迟导入：无 Chat 变体（pet.chat 被排除）下本函数不会被调用
    from .chat.providers import _make_ssl_context, normalize_chat_endpoint, build_browser_headers
    # 视觉独立端点仅在「不同聊天模型」时生效；同聊天模型时强制跟随聊天配置，
    # 否则残留的 GLM 地址会配上 ds 的模型名发出（modelCode 不存在）
    base_url = p.base_url if p.vision_same_as_chat else (p.vision_base_url or p.base_url)
    endpoint = normalize_chat_endpoint(base_url, p.chat_path)
    if messages_override is None:
        image_url = vision_payload.data_uri(jpeg_bytes, 'image/jpeg')
        note = app_info or '（拿不到前台窗口信息）'
        if user_text is None:
            user_text = (
                f'（参考元数据：主人当前前台应用为 {note}）\n'
                '这是主人当前的屏幕截图。用你的人设口吻回应一两句就好'
                '（关心、吐槽、好奇都可以）。请主要根据画面里正在发生的事情来回应；'
                '窗口标题只是参考信息，不要逐字念出，更不要只围绕标题发挥；'
                '也不要把画面内容逐条罗列出来。'
            )
            if memory_context:
                user_text += f"\n（陪伴记忆：{memory_context}）"
            # 自我识别：截图里通常也拍到了桌宠本体，不提示的话模型常把自己说成
            # 「桌面上的陌生动画角色」。点名角色显示名效果更好。
            name_part = f'「{pet_name}」' if pet_name else ''
            user_text += (
                '\n（身份提示：画面边缘或角落里如果有一个动漫风格的桌面宠物形象，'
                f'那就是你自己{name_part}——你在主人桌面上的化身。请以第一人称自然看待它'
                '（比如"我在你桌面上呢"），不要说成陌生软件或与己无关的角色。）'
            )
        messages = [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': user_text},
                {'type': 'image_url', 'image_url': {'url': image_url}},
            ]},
        ]
    else:
        messages = messages_override
    payload = {
        'model': resolve_vision_model(p),
        'messages': messages,
        'stream': False,
        'temperature': p.temperature,
        # ds 视觉模型是推理模型：reasoning 会先吃掉一大段 token，
        # 给太少（如 512）会 finish_reason=length、content 为空 → 必须留足预算
        'max_tokens': max(4096, min(int(p.max_tokens), 8192)),
    }
    model_name = payload['model']
    if model_name.lower().startswith('deepseek') and 'deepseek' in base_url.lower():
        # ds 视觉模型默认开推理（思考十几秒才说话），关掉后 1~2 秒直答
        payload['thinking'] = {'type': 'disabled'}
    headers = build_browser_headers({'Content-Type': 'application/json'})
    # 安全（高优先）：独立视觉端点（vision_same_as_chat=False）绝不能把聊天 Key
    # 一起发过去。只有与聊天同模型时才允许复用聊天 Key；独立端点只认视觉自己的
    # Key（含钥匙串解析），缺失时直接报错，绝不回退到聊天 Key。
    if p.vision_same_as_chat:
        api_key = p.api_key
    else:
        vkey = p.vision_api_key
        if not vkey and p.vision_api_key_ref:
            from .chat.models import SecretStore
            vkey = SecretStore().get(p.vision_api_key_ref)
        api_key = vkey
        if not api_key:
            raise VisionError('独立视觉服务未配置 API Key')
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers=headers,
        method='POST',
    )
    data = None
    last_error: Exception | None = None
    for attempt in range(3):  # 网络错误退避重试；429/过载（免费模型高峰常见）额外重试一次
        # 每次真实 HTTP 请求前消耗预算：主动识屏按真实请求次数计费，
        # 一次触发多次重试各自占用额度；预算耗尽则立即停止，不再发起请求。
        if consume_budget is not None:
            if not consume_budget():
                raise VisionError('每日请求上限已到，今天先陪你到这儿了')
        try:
            with urllib.request.urlopen(req, timeout=max(float(p.timeout), 60.0),
                                        context=_make_ssl_context(p.verify_ssl)) as resp:
                data = json.loads(resp.read().decode('utf-8', 'replace'))
            break
        except urllib.error.HTTPError as exc:
            # CPython 3.11 官方 urllib/response.py 的 addbase 继承
            # tempfile._TemporaryFileWrapper（3.12 起重构为继承 object）；
            # HTTPError(fp=None) 时 addinfourl.__init__ 未执行、实例缺 file 键，
            # exc.read() 会触发 KeyError('file')。防御：读不到响应体就当空处理，
            # 不影响状态码判断。
            try:
                detail = exc.read(2048).decode('utf-8', 'replace')
            except Exception:
                detail = ""
            if exc.code == 429 and attempt < 1:  # 429 最多重试 1 次
                last_error = exc
                time.sleep(2.0)  # 免费视觉模型高峰过载：稍等重试
                continue
            raise VisionError(_safe_detail(detail)) from exc
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
        if attempt < 2:
            time.sleep(1.0)
    if data is None:
        if isinstance(last_error, urllib.error.HTTPError):
            raise VisionError('模型当前访问量大（免费档高峰限流），稍后再点一次试试') from last_error
        reason = getattr(last_error, 'reason', last_error)
        raise VisionError(f'网络连接失败：{reason}')

    choices = data.get('choices') if isinstance(data, dict) else None
    if not choices:
        raise VisionError('视觉模型没说话（无 choices）')
    msg = choices[0].get('message') or {}
    content = msg.get('content')
    if isinstance(content, list):  # 部分实现把 content 拆成 parts
        content = ''.join(
            str(part.get('text', '')) for part in content
            if isinstance(part, dict) and part.get('type') == 'text'
        )
    text = content.strip() if isinstance(content, str) else ''
    if not text:
        finish = str(choices[0].get('finish_reason', ''))
        reasoning = msg.get('reasoning_content')
        if finish == 'length' and reasoning:
            raise VisionError('她想太多把话噎住了（思考超 token），再点一次试试')
        raise VisionError('视觉模型没说话（空回复）')
    return text


def ask_about_screen(image, app_info: str, system_prompt: str, p, pet_name: str = "",
                     user_text: str | None = None) -> str:
    """把截图（JPEG bytes）+ 前台窗口信息发给视觉模型，返回人设口吻的回应（非流式，一次拿整段）。
    现为 _post_vision_request 的薄封装；历史兼容：传入 Path/str 时会读取文件 bytes。
    ``user_text`` 见 ``_post_vision_request``：给定即整段取代默认用户文本。"""
    jpeg_bytes = (
        image if isinstance(image, (bytes, bytearray)) else Path(image).read_bytes()
    )
    return _post_vision_request(bytes(jpeg_bytes), app_info, system_prompt, p,
                                pet_name=pet_name, user_text=user_text)


def post_vision_messages(messages: list, p) -> str:
    """多轮视觉对话的出口：``messages`` 由调用方组好（首条用户消息可带图）。

    端点解析、Key 纪律（独立视觉端点绝不见聊天 Key）、重试与解析全部与
    :func:`ask_about_screen` 共用 ``_post_vision_request`` 的同一实现——
    本函数只是"messages 自带来"的那一个入口（截图问答浮窗的多轮对话用）。
    """
    return _post_vision_request(b"", "", "", p, messages_override=messages)
