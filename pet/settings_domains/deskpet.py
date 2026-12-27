# -*- coding: utf-8 -*-
"""设置页「桌宠」域装配体（C 线域拆分第二刀，接线契约同 ``ai.py``）。

**为什么是这一域**：域内是两个**互斥任务**——「它长什么样 / 唱不唱歌」与「它怎么动 /
怎么撞」，页内切成页内标签，首屏只管一个任务。它与骨架其余部分只通过两个认领/排布
闭包与 ``settings_music`` 既有的行构建器相连，不读 ``old_pages``、不碰搜索索引；搬出
来之后骨架少的是**一个职责**（这一域由哪些组、按什么顺序、哪个模块未激活时整组不挂
出），不是一串行。

**认领顺序即契约**（与 ``ai.py`` 同一条）：``claim("collision_*")`` / ``claim("music_*")``
/ ``claim("foobar_*")`` 仍在原位置、原顺序执行——``claim_prefix`` 扫的是骨架那份
``all_rows`` 快照，换顺序会换认领结果、也就换了「待分类（开发期）」的成员。因此骨架
里是**原地替换**成一行调用。

**行从哪来**：本域只做认领与排布。桌宠页的大部分行由骨架建页时构造，底部活动带行由
``pet/settings_pet_controls.py`` 构造，音乐关联的行由 ``pet/music/settings.py`` 构造。「角色与素材」的内容本体在
``pet/character_packs_page.py``，这里只加一张标签（硬行数预算口径同骨架注释）。

**不碰**：侧栏、页面栈、搜索索引与写盘——``music_*`` / ``collision_*`` 的键由骨架的
``_write_config`` 写回，时序不变。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtWidgets import QWidget

from .. import feature_activation as _fa
from ..music import settings as settings_music
from ..settings_pet_controls import floor_line_row
from ..settings_widgets import SettingRow, SettingsTabContainer

#: 骨架传进来的认领闭包：``claim("setting_id", ...)``。
Claim = Callable[..., list[SettingRow]]
#: 骨架传进来的排布闭包：``page_content([(组名, 行列表[, advanced]), ...])``。
PageContent = Callable[[Sequence[object]], QWidget]


def build_desk_pet_domain(
    dialog,
    *,
    claim: Claim,
    page_content: PageContent,
) -> SettingsTabContainer:
    """装配「桌宠」域的三张页内标签：显示与音乐 / 动作与碰撞 / 角色与素材。"""
    # 碰撞音效 2 行按 2026-09-17 定稿口径留在「桌宠」：开关紧跟碰撞开关，
    # 音量随物理参数进「碰撞参数（高级）」。
    collision_primary = claim("collision_enabled", "collision_sound_enabled")
    collision_advanced = claim(
        "collision_restitution",
        "collision_friction",
        "collision_mass_scale",
        "collision_impulse_cap",
        "collision_sound_volume",
    )
    # 音乐关联的故障恢复参数（标题格式 + 播放器路径）另立高级组：组名直说用途。
    # 组序裁定：高频组按使用频率递减（标签 1 内音乐关联第 2），高级组垫底其标签页。
    music_advanced = (
        claim("foobar_title_format") + settings_music.build_music_player_rows(dialog))
    # 音乐模块未激活：等价于 todo 组形态——两组的行**照常 claim**（防掉「待分类」
    # 并保有控件），但不挂进标签页、保存也不写回；重新激活后原样回来。
    music_rows = claim("music_sing", "music_lyric", "music_lyric_lead", "music_browser_media", "foobar_lyrics")
    music_on = _fa.is_active("music")
    # 「桌宠」域（2026-10-08 第二刀）：域内是两个**互斥任务**——「它长什么样 /
    # 唱不唱歌」与「它怎么动 / 怎么撞」，页内切成两个标签，首屏只管一个任务。
    # 侧栏域清单是外部契约（深链/搜索跳域语义不变）；搜索命中另一标签的行时由
    # 骨架的 _search_settings 的 activate_for_descendant 自动切标签。
    pet = SettingsTabContainer(dialog)
    pet.addTab(
        "display_music",
        "显示与音乐",
        page_content(
            [
                ("显示", claim("scale", "bubble_text_scale", "pet_opacity")),
                # 音乐模块未激活：两组的行已 claim（上面），这里不挂出
                *([("音乐关联", music_rows)] if music_on else []),
                *([(settings_music.advanced_group_title(dialog), music_advanced, True)]
                  if music_on else []),
            ]
        ),
    )
    pet.addTab(
        "motion_collision",
        "动作与碰撞",
        page_content(
            [
                ("动画与移动", [*claim("playback_speed", "animation_gap", "idle_low_fps", "no_move"),
                              floor_line_row(dialog)]),
                ("拖拽与弹射", claim("drag_physics", "drop_gravity", "throw_strength", "slingshot_enabled", "lock_position", "shift_drag")),
                ("边缘探头", claim("edge_probe")),
                ("生小肥鱼", claim("spawn_inherit_size", "spawn_scale", "clear_spawned_pets")),
                ("多开碰撞", collision_primary),
                ("碰撞参数（高级）", collision_advanced, True),
            ]
        ),
    )
    # 「角色与素材」：角色包清单与分件下载（内容本体在 pet/character_packs_page.py，
    # 骨架有硬行数预算，只许接线）。放最后一张标签页：进「桌宠」域默认仍是
    # 「显示与音乐」，不把素材清单顶到最前面。
    from ..character_packs_page import build_content as _build_packs_content
    pet.addTab("character_packs", "角色与素材", _build_packs_content(dialog))
    return pet
