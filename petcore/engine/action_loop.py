"""按已校准的素材切点回绕。帧号从零起算，exit_start 是第一帧收尾。"""

from dataclasses import dataclass

from ..contracts.content import AnimationSpec


@dataclass(frozen=True, slots=True)
class ActionLoop:
    kind: str
    frames: int
    loop_start: int
    loop_stop: int  # 半开区间，允许跳过与收尾无关的剧情
    exit_start: int

    def target(self, frame: int, releasing: bool) -> int | None:
        if releasing:
            # 短任务也先拿出电脑。飞行则停稳就落地，不再补起飞动作。
            if frame < self.exit_start and (self.kind == "throw" or frame >= self.loop_start):
                return self.exit_start
        elif frame >= self.loop_stop:
            return self.loop_start
        return None


# 帧序列目录含源文件摘要，同名替换素材不套旧切点。精灵表另验网格和帧数。
_SEQUENCES = {
    "原地小憩沉眠.g31d4a6b36a29": ActionLoop("sleep", 241, 111, 165, 165),
    "吃午餐.ge48a70e61d93": ActionLoop("eat", 241, 35, 190, 190),
    "原地跳跃抓碎头顶物品.gccb906c677c7": ActionLoop("jump", 241, 126, 155, 155),
    "原地敲击桌面互动.ga40f481e89ab": ActionLoop("tap", 241, 62, 177, 196),
    "可爱宅舞.g4f737e44ea67": ActionLoop("dance", 241, 57, 183, 183),
    "下五子棋.g0802b6b808f4": ActionLoop("chess", 241, 49, 144, 144),
    "原地专心玩魔方.gad54da175ba8": ActionLoop("cube", 241, 71, 163, 189),
    "原地蹲下玩玩具汽车.g3ec9978ce366": ActionLoop("car", 241, 99, 188, 188),
    "三球抛接.ga64c08a4b7e5": ActionLoop("juggle", 241, 98, 151, 176),
    "吃Token.gd46ef798fb18": ActionLoop("token", 241, 44, 103, 175),
    "写代码.g0441287737cd": ActionLoop("work", 241, 41, 188, 188),
    "被鼠标拖拽悬空反馈.g31373a860266": ActionLoop("throw", 241, 34, 188, 203),
}
_SHEETS = {
    ("写代码", 15): ActionLoop("work", 120, 36, 78, 78),
    ("被鼠标拖拽悬空反馈", 15): ActionLoop("throw", 120, 34, 90, 90),
    ("工作加班", 45): ActionLoop("work", 360, 52, 180, 316),
}


# 顺序即菜单顺序。抛掷由物理接管，不作为可锁定的状态。
STATE_LABELS = {
    "work": "工作",
    "sleep": "睡觉",
    "eat": "吃饭",
    "jump": "空中悬停",
    "tap": "敲桌子",
    "dance": "跳舞",
    "chess": "下五子棋",
    "cube": "玩魔方",
    "car": "玩小汽车",
    "juggle": "抛接球",
    "token": "吃 Token",
}


def action_loop(spec: AnimationSpec) -> ActionLoop | None:
    if spec.frameseq_dir is not None:
        return _SEQUENCES.get(spec.frameseq_dir.name)
    sheet = spec.sheet
    if sheet is None or (sheet.frame_width, sheet.frame_height, sheet.columns, sheet.fps) != (640, 360, 8, 12):
        return None
    loop = _SHEETS.get((spec.name, sheet.rows))
    return loop if loop and sheet.frame_count == loop.frames else None
