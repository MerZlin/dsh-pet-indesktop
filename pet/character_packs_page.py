# -*- coding: utf-8 -*-
"""设置页「角色与素材」——角色包列表与分件下载。

**为什么单独成模块**：``modern_settings_dialog.py`` 有硬行数预算且明文规定
「再往上帝类里塞新页面时只许降不涨」。对话框里只留三行接线，页面本体在这里。

数据侧（:func:`installed_packs`）是纯函数、可单测；Qt 部分只负责把数据画出来 +
把下载丢到后台线程（绝不在 GUI 线程下载/解压）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QProgressBar,
                               QPushButton, QVBoxLayout, QWidget)

from . import pack_download as pd
from . import pack_runtime
from . import qt_delivery
from .confirm_ui import widget_parent
from .settings_widgets import CollapsibleGroup, SettingsSection
from .updater import REPO, _trusted_https_url

ENV_REGISTRY = "PET_PACK_REGISTRY"

#: 官方角色包清单地址（按序尝试）。清单随仓库 main 分支更新——**发新素材包不需要
#: 用户更新应用**（这是清单不内置的原因）。``PET_PACK_REGISTRY`` 环境变量仍可
#: 整体覆盖（测试/自建源）。
#:
#: 链路设计（实机踩出来的）：jsdelivr 三镜像优先（国内拉小文件快，但新清单要等
#: main 合并 + 缓存刷新，且偶发不可达）；**Release 资产地址兜底**（首次发布后就
#: 永远存在，jsdelivr 404/不可达时用户不至于看到空页）。主清单以 main 为准，
#: Release 副本由发布脚本同步（见 docs/PACK-PUBLISHING.md §3）。
DEFAULT_REGISTRY_URLS: tuple[str, ...] = (
    f"https://cdn.jsdelivr.net/gh/{REPO}@main/packs-index.json",
    f"https://fastly.jsdelivr.net/gh/{REPO}@main/packs-index.json",
    f"https://gcore.jsdelivr.net/gh/{REPO}@main/packs-index.json",
    f"https://github.com/{REPO}/releases/download/assets-v1/packs-index.json",
)


def registry_urls() -> list[str]:
    """清单地址列表（按序尝试）；环境变量覆盖时只有一条。"""
    override = os.environ.get(ENV_REGISTRY, "").strip()
    if override:
        return [override]
    return list(DEFAULT_REGISTRY_URLS)


def _version_tuple(text: str) -> tuple[int, ...]:
    nums: list[int] = []
    for piece in str(text).strip().lstrip("vV").split("."):
        try:
            nums.append(int(piece))
        except ValueError:
            nums.append(0)
    return tuple(nums)


def app_supports(app_min: str) -> bool:
    """当前应用版本是否满足包的 ``app_min``（不满足的包显示但置灰，不隐藏）。"""
    from .updater import APP_VERSION
    have, want = _version_tuple(APP_VERSION), _version_tuple(app_min or "0")
    n = max(len(have), len(want))
    return have + (0,) * (n - len(have)) >= want + (0,) * (n - len(want))


def _on_use_clicked(version_dir, button: QPushButton | None = None,
                    card=None) -> None:
    """按钮回调：写活动包指针（**重启后生效**），结果**显示在按钮上**。

    终审：激活失败只记日志 = 用户以为成功了。成功 → 按钮变「已选择，重启后生效」
    并置灰；被拒（core 不闭环 / 已安排删除）→ 按钮恢复并显示**具体**原因。
    """
    pending = pack_runtime.is_delete_requested(version_dir)
    try:
        ok = use_pack(version_dir)
    except Exception:      # noqa: BLE001 - 激活失败不该炸设置页
        logging.getLogger(__name__).warning('激活素材包失败', exc_info=True)
        ok = False
    if button is not None:
        if ok:
            button.setText("已选择，重启后生效")
            button.setEnabled(False)
        elif pending:
            button.setText("使用这套（已安排删除）")
            button.setEnabled(True)
        else:
            button.setText("使用这套（core 不完整，不可激活）")
            button.setEnabled(True)
    if card is not None and not ok:
        try:
            if pending:
                card.set_info("这套已安排删除（下次启动生效）：先点「取消删除」再使用。")
            else:
                card.set_info("这套的日常动作（待机/移动/转向/点击/拖拽）不完整，"
                              "先把 core 分件下全再启用。")
        except RuntimeError:
            pass
    if not ok:
        logging.getLogger(__name__).warning(
            '激活素材包被拒绝（已安排删除 / core 不闭环）: %s', version_dir)


def use_pack(version_dir) -> bool:
    """把已装的一套设为**活动包**（"使用这套"）。**重启后生效**。

    装完不自动切：这一步是用户显式选择。core 不闭环的版本会被 `set_active`
    拒绝（返回 False），页面据此提示而不是假装成功。播放进程在下次启动时
    校验指针并应用（PACK-MARKET-DESIGN-v2 §3：首版不做热切换）。

    **已安排删除的包不接受启用**：那套会在下次启动被整个删掉，现在写指针等于
    让用户下次启动突然没素材。要留下它就先在上面的列表里「取消删除」。
    """
    if pack_runtime.is_delete_requested(version_dir):
        return False
    from . import character_pack as cp
    return cp.set_active(Path(version_dir))


def enable_pack(version_dir) -> bool:
    """「启用」= 写活动包指针（与「使用这套」同一件事，二期把它叫对名字）。"""
    return use_pack(version_dir)


def disable_pack(character_id) -> tuple[bool, str]:
    """「停用」= 删掉活动包指针，回退到内置素材（**重启后生效**）。

    停用不删素材：装的那几套还在列表里，随时能再启用。没有指针时说清楚
    "本来就没启用"，不许回一个假的成功。

    **指针要按每个角色根找**（不是只看写入根）：写入根从用户数据目录改到程序目录
    之前装的那套，``active.json`` 留在旧根里。只查写入根会答"本来就没启用"，而
    删除侧（``delete_refusal``）对着同一套说"正在使用：先点停用再删除"——两条路
    互相推诿，用户只能手改文件才删得掉那套素材。发现链本来就是"第一个带指针的根
    生效"，所以停用要把该角色在**所有根**里的指针一起撤掉；只撤写入根会留下旧根
    那份，下次启动照旧启用。
    """
    cid = str(character_id)
    removed = 0
    failure = ""
    for root in pack_runtime.install_roots():
        pointer = Path(root) / cid / "active.json"
        if not pointer.is_file():
            continue
        try:
            pointer.unlink()
        except OSError as exc:
            logging.getLogger(__name__).warning('停用角色包失败: %s', exc)
            failure = failure or str(exc)
            continue
        removed += 1
    if failure:
        return False, f"停用失败：{failure}"
    if not removed:
        return False, "该角色当前没有启用角色包（无需停用）"
    return True, "已停用角色包，回退内置素材（重启后生效）"


def _inside_characters_root(folder: Path) -> bool:
    """``<某个角色根>/<角色 id>/<版本目录>`` 且真的存在——删除的唯一准入形状。

    认**每个**角色根而不只写入根：旧位置（用户数据目录）里的包同样能安排删除，
    否则升级前装的素材在设置页里既看得到又删不掉。判据仍是"解析后的真实路径
    相对某个根正好两段"，`..`/junction/软链越界一律落空。
    """
    try:
        target = Path(folder).resolve()
    except (OSError, ValueError):
        return False
    for root in pack_runtime.install_roots():
        try:
            rel = target.relative_to(Path(root).resolve())
        except (OSError, ValueError):
            continue
        if len(rel.parts) == 2:
            return True
    return False


def delete_refusal(version_dir) -> str:
    """安排删除前的**只判不删**检查（空字符串 = 可以往下走）。

    四条拒绝理由按优先级排列，每条都点明下一步怎么做：
    1. 目标不是 ``<角色根>/<id>/<版本>`` 形状（防止被拼出来的路径删到根之外）；
    2. 目标是**当前启用**的那套（先停用：否则用户下次启动突然没素材，
       而且看不出是谁删的）；
    3. 活动指针 ``active.json`` 存在但**读不懂**：没法确认它是不是正在用的那套，
       先修好指针或停用该角色；
    4. 包里残留旧版（未发布）的包内标记 ``.delete-requested.json``：有人手改过，
       请先手动处理那个文件。

    **实例锁不在拒绝理由里**（诊断用途）：删除动作一律是"安排到下次启动"
    （见 :func:`delete_pack`），不依赖"主程序此刻是否持锁"这种可能被骗的判定。
    """
    folder = Path(version_dir)
    if not _inside_characters_root(folder):
        return "不是角色包目录（已拒绝删除）"
    state = pack_runtime.active_state(folder)
    if state == pack_runtime.ACTIVE_YES:
        return "这套正在使用：先点「停用」再删除"
    if state == pack_runtime.ACTIVE_UNKNOWN:
        return ("该角色的活动指针（active.json）读不出来：不确定这套是否正在使用，"
                "先点「停用」或修好 active.json 再删除")
    if pack_runtime.has_legacy_marker(folder):
        return ("这套里有旧版留下的删除标记（.delete-requested.json）：请先手动删掉"
                "那个文件，再重新安排删除")
    return ""


def delete_pack(version_dir) -> tuple[bool, str]:
    """安排删除一套角色包：**只写标记，不当场删**（唯一 rmtree 在启动清理里）。

    为什么不看主程序在不在：主程序允许在实例锁没真正持有时启动，设置进程就会把
    "锁文件缺失"当成"没人用"而当场 rmtree 掉正在播放的素材。所以删除动作与锁彻底
    解耦——任何合法且非活动的包都写 ``<角色根>/<id>/.delete-requested/<版本>.json``，
    由主程序**下次启动时、任何素材库/角色枚举之前**统一删除
    （``pack_runtime.cleanup_requested``，接线见 ``pet/app.py::main``）。

    两种失败都如实返回（不许"点了没反应"，更不许谎报已安排）：拒绝见
    :func:`delete_refusal`；标记写不进去返回 False + 原因。
    """
    folder = Path(version_dir)
    refusal = delete_refusal(folder)
    if refusal:
        return False, refusal
    try:
        pack_runtime.request_delete(folder)
    except OSError as exc:
        logging.getLogger(__name__).warning('安排删除角色包失败: %s', exc)
        return False, f"安排删除失败（未能写入删除标记）：{exc}"
    return True, "已安排删除：下次启动后生效"


def cancel_delete_pack(version_dir) -> tuple[bool, str]:
    """撤销「下次启动删除」（幂等，页面「取消删除」按钮的后端）。

    没有请求时说清楚"本来就没安排"，不许回一个假的成功。
    """
    folder = Path(version_dir)
    if not pack_runtime.is_delete_requested(folder):
        return False, "这套没有安排删除（无需取消）"
    if not pack_runtime.cancel_delete(folder):
        return False, "取消删除失败：写不进删除标记所在目录"
    return True, "已取消删除，这套素材保留"


def _split_folder(folder: str) -> tuple[str, str, str]:
    """版本目录名 → ``(version, variant, WxH)``；形状不符时按原名兜底。"""
    parts = str(folder).rsplit("-", 2)
    if len(parts) != 3:
        return str(folder), "base", ""
    return parts[0], parts[1], parts[2]


def available_updates(rows, packs) -> dict[str, str]:
    """已安装套 → 可更新到的版本号（``{"<id>/<folder>": "2.1.0"}``）。

    判据只认**同一条产品线**：同角色 id、同变体、同画布；版本号更大才算更新
    （变体/分辨率是并存的另一套，不是这一套的更新）。纯函数，不联网——清单
    由调用方给（页面在后台拉取成功后重算）。
    """
    best: dict[str, tuple[tuple[int, ...], str]] = {}
    for pack in packs or ():
        try:
            pack_version = _version_tuple(pack.version)
            pack_canvas = (int(pack.canvas[0]), int(pack.canvas[1]))
        except (AttributeError, TypeError, ValueError, IndexError):
            continue
        for row in rows or ():
            if row.get("id") != pack.id:
                continue
            version, variant, _wh = _split_folder(row.get("folder"))
            if variant != pack.variant:
                continue
            try:
                row_canvas = (int(row["canvas"][0]), int(row["canvas"][1]))
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            if row_canvas != pack_canvas:
                continue
            if pack_version <= _version_tuple(version):
                continue
            key = f"{row['id']}/{row['folder']}"
            current = best.get(key)
            if current is None or pack_version > current[0]:
                best[key] = (pack_version, str(pack.version))
    return {key: value[1] for key, value in best.items()}


def sound_target_dir(root=None) -> Path | None:
    """动作音效扫描对象：活动包的素材目录（没有活动包就取列表里第一套）。

    判据**只有这一处**：「角色与素材」页那一行状态与设置页「动作音效包」面板（导入
    与试听列表）都调它。两处各写一份"哪一包算数"迟早分叉，而分叉的表现是"页面说 3
    段、试听列表却只有 1 行"。
    """
    rows = installed_packs(root) if root is not None else installed_packs()
    target = next((r["path"] for r in rows if r.get("active")), None)
    if target is None and rows:
        target = rows[0]["path"]
    return Path(target) if target is not None else None


def action_sound_status(root=None, data_dir=None) -> str:
    """动作音效的一句话状态（空态必须如实，不许写"已就绪"）。

    取活动包（没有活动包就取列表里第一套）作为扫描对象；素材来自
    ``pet.action_sound`` 的三层解析（安装清单 > 包内同名/manifest > 自定义覆盖）。

    自定义音效那一层扫的是**配置目录**，必须与播放器同一个真源：``data_dir`` 由
    设置页注入对话框的 ``config.dir``（播放器 ``action_sound_wiring.index_for``
    读的就是它），缺省时由 :func:`config_data_dir` 现算同一来源的值。**不要**从
    角色根反推这个目录——素材默认装在程序目录时，父目录是程序目录而不是配置目录。
    """
    from . import action_sound

    target = sound_target_dir(root)
    if target is None:
        return "动作音效：还没有已安装的角色包（角色包未提供音效素材）"
    index = action_sound.load_sound_index(target, config_data_dir(data_dir))
    if not len(index):
        return "动作音效：0 段（角色包未提供，可放自定义 wav 覆盖）"
    return f"动作音效：已就绪 {len(index)} 段（随角色包/自定义目录）"


def config_data_dir(config_dir=None) -> Path:
    """配置目录（自定义音效 ``sounds/actions/`` 落在这里）——与播放器**同一个真源**。

    播放器经 ``pet/action_sound_wiring.index_for`` 读的就是 ``Config.dir``；这里让
    同一个类回答同一个问题，**不**在本模块重算路径，也**不**从角色根反推：
    ``characters_root()`` 默认是程序目录，它的父目录不是配置目录（默认安装时正是
    这个错口径让页面把用户放好的自定义音效数成 0 段）。

    设置页（:func:`build_content`）把对话框自己那份 ``config.dir`` 传进来，免得同一
    个进程里再构造第二份 Config；没传时现问一份同源的值。
    """
    if config_dir is not None:
        return Path(config_dir)
    from .config import Config

    return Config().dir



def characters_root() -> Path:
    """角色包安装根目录（**单一写入根**）。

    优先级：``PET_PACK_DIR`` 环境变量（测试/自定义）→ 程序所在目录下的
    ``characters/``（冻结态 ``<exe 目录>``、开发态 ``<cwd>``，与发现链第一项同
    算法）→ 该目录真写不进去时回落用户数据目录（``catalog.user_characters_dir()``）。

    历史：最早写内置 ``assets/characters``（受保护、升级被覆盖）；后来取第一个
    外部根（exe 同目录/cwd）——可能受保护装不上、换工作目录就装丢（终审点名）；
    再后来一刀切固定用户数据目录，于是「桌宠装在 D 盘、素材默默堆进 C 盘」（用户
    反馈）。现在优先程序目录，**只有确实写不进去**才回落——回落有实测探针兜底，
    不再是"怕装不上所以干脆不装旁边"。

    实现只有一份：``pack_runtime.characters_root``（主程序启动清理也要解析同一个
    根，两处各写一遍必然漂）。
    """
    return pack_runtime.characters_root()


def install_location_hint() -> str:
    """「素材装到哪」的一句实话（含真实路径；回落时说明为什么不在程序旁边）。

    文案只讲用户看得懂的事：路径 + 是不是跟程序放一起；不写环境变量名、不写
    JSON 字段这类实现术语（设置页文案纪律）。
    """
    root = characters_root()
    source = pack_runtime.characters_root_source()
    if source == pack_runtime.ROOT_SOURCE_ENV:
        return f"角色素材会装到 {root}（这个位置由启动方式指定）。"
    if source == pack_runtime.ROOT_SOURCE_PROGRAM:
        return (f"角色素材会装到 {root}（就在桌宠程序所在目录）；"
                "该目录写不进去时自动改用用户数据目录。")
    return (f"角色素材会装到 {root}（用户数据目录：程序所在目录写不进去，"
            "已自动回落）。")


def installed_packs(root: Path | str | None = None) -> list[dict]:
    """扫描已安装角色包：``<root>/<id>/<version>-<variant>-<WxH>/character.json``。

    返回按 id/版本排序的字典列表；索引读不出的目录跳过（不让一条坏包掀翻列表）。
    每一行都带 ``root``（这套包所在的角色根），界面据此区分"跟程序放一起的"和
    "以前留在用户数据目录里的"。

    ``root`` 给了只扫那一个根；没给就扫 ``pack_runtime.install_roots()`` 的每个根
    ——写入根改到程序目录以后，老用户留在用户数据目录里的包必须还列得出来，否则
    升级一次设置页就空了（运行时仍能播，界面却说没有，等于骗人）。
    """
    if root is not None:
        return _installed_packs_in(Path(root))
    out: list[dict] = []
    seen: set[str] = set()
    for candidate in pack_runtime.install_roots():
        for row in _installed_packs_in(candidate):
            try:
                key = str(Path(row["path"]).resolve())
            except (OSError, RuntimeError, ValueError):
                key = str(row["path"])
            if key in seen:
                continue      # 同一个真实目录被两个根指到（junction/短路径）
            seen.add(key)
            out.append(row)
    out.sort(key=lambda row: (row["id"], row["folder"]))
    return out


def _installed_packs_in(base: Path) -> list[dict]:
    """在一个角色根里枚举已安装包（``installed_packs`` 的实体）。"""
    out: list[dict] = []
    if not base.is_dir():
        return out
    for index_path in sorted(base.glob("*/*/character.json")):
        try:
            index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(index, dict):
            continue
        folder = index_path.parent
        clips = index.get("clips") or []
        parts: dict[str, int] = {}
        total_bytes = 0
        for clip in clips:
            part = str(clip.get("part") or "core")
            parts[part] = parts.get(part, 0) + 1
            total_bytes += int(clip.get("bytes") or 0)
        out.append({
            "id": str(index.get("id") or folder.parent.name),
            "name": str(index.get("name") or index.get("id") or folder.parent.name),
            "folder": folder.name,
            "path": folder,
            "root": base,
            "canvas": index.get("canvas") or [0, 0],
            "pipeline": index.get("pipeline") or "",
            "clips": len(clips),
            "parts": parts,
            "bytes": total_bytes,
        })
    # 「当前使用」= active.json 指针指向的那套（不是版本号最高的那套）。
    # 「诊断提示」= 主程序是否在跑 / 锁读不读得出来（只影响文案，不影响删除：
    # 删除一律安排到下次启动，见 pack_runtime）。都可能为空字符串。
    # 「已安排删除」= 包目录外留着「下次启动删除」标记：卡片改显示取消入口。
    for row in out:
        row["active"] = _is_active(row["path"])
        row["active_unknown"] = (pack_runtime.active_state(row["path"])
                                 == pack_runtime.ACTIVE_UNKNOWN)
        row["in_use"] = pack_runtime.in_use_reason(row["path"])
        row["pending_delete"] = pack_runtime.is_delete_requested(row["path"])
    out.sort(key=lambda r: (r["id"], r["folder"]))
    return out


def pending_deletions(root: Path | str | None = None) -> list[dict]:
    """所有「已安排删除」的项（**含残包**），设置页据此给取消入口。

    为什么不从 :func:`installed_packs` 派生：那里按 ``character.json`` 枚举，删到
    一半的残包根本没有索引、会整个消失，于是用户既看不到"已安排删除"，也点不到
    「取消删除」——标记成了 UI 上的黑洞。所以这里独立枚举标记，并标出
    ``residue``（没有可用索引、只剩残留目录）。

    返回项：``{"id", "folder", "path", "residue", "requested_at", "pid"}``。

    ``root`` 给了只看那一个根；没给就按 ``pack_runtime.install_roots()`` 的每个根
    分别枚举（与 :func:`pack_runtime.cleanup_requested` 同一个根集合）。
    """
    bases = [Path(root)] if root is not None else list(pack_runtime.install_roots())
    rows: list[dict] = []
    for base in bases:
        installed = {Path(row["path"]) for row in _installed_packs_in(base)}
        for item in pack_runtime.list_requested(base):
            row = dict(item)
            row["residue"] = Path(item["path"]) not in installed
            rows.append(row)
    rows.sort(key=lambda row: (row["id"], row["folder"]))
    return rows


def _is_active(folder: Path) -> bool:
    """该版本是否是所在角色的活动包（三态里的"明确是"，见 pack_runtime.active_state）。

    指针**读不懂**时必须报"不活动"（卡片按普通包渲染），删除侧另有一条拒绝理由
    兜住——不能因为读不懂就把这套当"没人用"。
    """
    return pack_runtime.active_state(folder) == pack_runtime.ACTIVE_YES


def _fmt_mb(n: int) -> str:
    return f"{n / 1048576:.0f} MB" if n else "—"


def _is_old_place(row: dict, write_root: Path) -> bool:
    """这套包是不是在"旧位置"（不是当前写入根）里？

    判据是**真实路径**比较：``installed_packs`` 会给每行带上它所在的 ``root``，
    junction/短路径/大小写不同的同一个目录不能被判成两个地方。解析不了就按
    "不是旧位置"处理——宁可少一句说明，也不要把当根的包标成"旧位置"。
    """
    root = row.get("root")
    if root is None:
        return False
    try:
        return Path(root).resolve() != Path(write_root).resolve()
    except (OSError, RuntimeError, ValueError):
        return False


#: 画布 → 用户能读的画质档名（720p 高清包落地时同一张表直接生效）
_QUALITY_LABELS = {(640, 360): "标清", (1280, 720): "高清"}


def _quality_label(canvas) -> str:
    return _QUALITY_LABELS.get((int(canvas[0]), int(canvas[1])),
                               f"{canvas[0]}×{canvas[1]}")


def _friendly_error(text) -> str:
    """下载失败的人话版（URL / 字节数 / 异常细节不甩到用户脸上）。"""
    t = str(text)
    if "磁盘空间不足" in t:
        return t
    if "另一个下载" in t or "另一个安装" in t:
        return "另一个下载任务正在进行，请稍候"
    if "未完成的安装事务" in t:
        return "上次安装未收尾，请重启应用后重试"
    if "sha256 不符" in t or "校验失败" in t:
        return "下载内容校验失败，请重试"
    if "字节数不符" in t or "没有可用的下载地址" in t or "urlopen" in t.lower():
        return "网络连接多次中断（已保留断点），请重试"
    # 兜底：URL 一律抹成「下载源」，只留短句
    return re.sub(r"https?://\S+", "下载源", t)[:80]


def _parse_part_filename(path: Path) -> tuple[str, str] | None:
    """从分件文件名解析 ``(角色 id, 版本目录名)``。

    发布门产物的命名是 ``<id>-<version>-<variant>-<WxH>.<part>.zip``
    （``shenshen-2.0.0-base-640x360.extra3.zip``）。用户手动下载的文件叫别的
    名字就拒掉（版本目录名没法猜——猜错了装成"另一个包"）。
    """
    m = re.match(r"^([A-Za-z0-9_-]+)-([0-9][A-Za-z0-9._-]*)-([A-Za-z0-9_-]+)-(\d+x\d+)\.[A-Za-z0-9_-]+\.zip$",
                 path.name)
    if not m:
        return None
    cid, version, variant, wh = m.group(1), m.group(2), m.group(3), m.group(4)
    from .catalog import is_reserved_character_id
    if is_reserved_character_id(cid):
        # 保留命名空间（助手）不是角色：本地文件安装与注册表安装走同一条拒绝口径
        return None
    return cid, f"{version}-{variant}-{wh}"


class _LocalInstaller(QWidget):
    """「从本地文件安装…」：选一个分件 zip，走与应用内下载**完全相同**的安装闸
    （解包预算 / 结构校验 / 发行身份 / 能播验证 / 事务安装）。"""

    done = Signal(str, bool)

    def __init__(self, parent=None, *, on_installed=None, on_changed=None):
        super().__init__(parent)
        self._on_installed = on_installed
        self._on_changed = on_changed
        self._btn = QPushButton("从本地文件安装…", self)
        self._btn.clicked.connect(self._pick)
        self._status = QLabel("", self)
        self._status.setObjectName("settingHint")
        self.done.connect(self._on_done)

    def button(self) -> QPushButton:
        return self._btn

    def status(self) -> QLabel:
        return self._status

    def _pick(self) -> None:
        from PySide6.QtWidgets import QFileDialog
        selected, _ = QFileDialog.getOpenFileName(
            self, "选择角色包分件", str(Path.home()),
            "角色包分件 (*.zip)")
        if not selected:
            return
        path = Path(selected)
        parsed = _parse_part_filename(path)
        if parsed is None:
            self._status.setText(
                "文件名需为 <角色>-<版本>-<变体>-<宽x高>.<分件>.zip 格式"
                "（与发布页一致，例如 shenshen-2.0.0-base-640x360.extra3.zip）")
            return
        cid, folder = parsed
        self._btn.setEnabled(False)
        self._status.setText("安装中…")
        # worker 只拿这个投递口（weakref，不持有本控件）：卡片重建/销毁后这一次结局
        # 记一句丢弃，线程里不会出现 "Signal source has been deleted"，也不会把
        # 「安装中…」永久留在界面上（能显示界面的那份控件还在时，结局一定落得下去）。
        post = qt_delivery.live_signal(self, "done", what="本地素材安装结局")

        def work() -> None:
            try:
                # 与「可下载」同一口径：这套已经在某个角色根里就装回那里，
                # 手动装一个补分件不会把一套素材拆到两个根。
                target = pack_install_target(cid, folder)
                info = pd.install_part(path, target)
                post(f"已安装 {info['clips']} 段，重启后生效", True)
            except Exception as exc:      # noqa: BLE001 - 失败要显示给用户
                post(f"失败：{_friendly_error(exc)}", False)

        threading.Thread(target=work, daemon=True, name="pack-local-install").start()

    def _on_done(self, text: str, ok: bool) -> None:
        # 按钮/状态标签可能已随卡片重建被删（逻辑对象活着、可见对象死了）：
        # 与 _RegistryLoader._emit 同纪律，死了就丢，_rerender 会重建出新状态。
        try:
            self._status.setText(text)
            # 本地安装完成后按钮必须**恢复可点**（P2：离线/清单为空时页面
            # 没有 _entries 不会重建入口，不许一次成功后入口永久禁用）
            self._btn.setEnabled(True)
        except RuntimeError:
            pass
        if ok:
            for cb in (self._on_installed, self._on_changed):
                if cb is not None:
                    try:
                        cb()
                    except Exception:      # noqa: BLE001
                        logging.getLogger(__name__).debug('装完刷新失败', exc_info=True)


#: 状态徽标（rich text 彩色圆点；蓝=当前使用、绿=已安装、灰=未安装、黄=需升级）
_BADGE_ACTIVE = "<span style='color:#3a7bd5'>●</span> 当前使用"
_BADGE_NONE = "<span style='color:#999999'>○</span> 未安装"
_BADGE_INSTALLED = "<span style='color:#3d9a50'>●</span> 已安装"
#: 已安排删除（红点）：下次启动会被删掉，只剩「取消删除」
_BADGE_PENDING_DELETE = "<span style='color:#c0392b'>●</span> 已安排删除"


def _badge_installed(done: int, total: int) -> str:
    return f"<span style='color:#3d9a50'>●</span> 已装 {done}/{total}"


def _badge_update(version: str) -> str:
    """有更新（黄点）：远端清单里有同一条产品线的更高版本。"""
    return f"<span style='color:#c08a2e'>●</span> 可更新 {version}"


def _on_disable_clicked(character_id: str, button: QPushButton | None = None,
                        card: "_PackCard | None" = None) -> None:
    """「停用」按钮回调：结果**显示在卡片上**（失败不许静默）。"""
    ok, text = disable_pack(character_id)
    if card is not None:
        try:
            card.set_info(text)
        except RuntimeError:
            pass
    if button is not None:
        try:
            button.setEnabled(not ok)
        except RuntimeError:
            pass


def _on_delete_clicked(version_dir, card: "_PackCard | None" = None,
                       on_changed=None) -> None:
    """「删除」按钮回调：**先确认再安排**，成功/失败/取消三个终态都要看得见。

    删除永远是"安排到下次启动"（当场不删任何素材）：确认框把这件事说清楚，别让
    用户以为点完就没了。明知会被拒（形状不对 / 当前启用 / 活动指针读不懂 /
    旧版包内标记残留）就不弹确认框——直接把原因写在卡片上。
    """
    from PySide6.QtWidgets import QMessageBox

    folder = Path(version_dir)
    refusal = delete_refusal(folder)
    if refusal:
        if card is not None:
            try:
                card.set_info(refusal)
            except RuntimeError:
                pass
        return
    answer = QMessageBox.question(
        widget_parent(card), "安排删除角色包",
        f"确定安排删除「{folder.name}」吗？\n\n"
        f"下次启动桌宠时删除（现在不会删正在用的素材），期间可以取消。",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No)
    if answer != QMessageBox.StandardButton.Yes:
        if card is not None:
            try:
                card.set_info("已取消删除")
            except RuntimeError:
                pass
        return
    ok, text = delete_pack(folder)
    if not ok:
        if card is not None:
            try:
                card.set_info(text)
            except RuntimeError:
                pass
        return
    if on_changed is not None:
        try:
            on_changed()
        except Exception:      # noqa: BLE001 - 重建失败不改删除结果
            logging.getLogger(__name__).debug('删完刷新失败', exc_info=True)


def _on_cancel_delete_clicked(version_dir, card: "_PackCard | None" = None,
                              on_changed=None) -> None:
    """「取消删除」回调：撤掉下次启动删除标记，素材留在原地（结果写卡片）。"""
    ok, text = cancel_delete_pack(version_dir)
    if card is not None:
        try:
            card.set_info(text)
        except RuntimeError:
            pass
    if ok and on_changed is not None:
        try:
            on_changed()
        except Exception:      # noqa: BLE001 - 重建失败不改取消结果
            logging.getLogger(__name__).debug('取消删除后刷新失败', exc_info=True)


def _preview_pixmap(target: Path) -> QPixmap | None:
    """包预览图：core 的 idle 第一段首帧（96×54；读不到就给 None，卡片显示占位）。"""
    try:
        idle_root = Path(target) / "anim" / "idle"
        if not idle_root.is_dir():
            return None
        for clip in sorted(idle_root.iterdir()):
            frame = clip / "f_0001.webp"
            if frame.is_file():
                pm = QPixmap(str(frame))
                if not pm.isNull():
                    return pm.scaled(96, 54, Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation)
    except OSError:
        pass
    return None


class _PackCard(QFrame):
    """一个素材包一张卡（复用 ``settingsCard`` 样式令牌）。

    布局：左预览图 96×54，右侧 标题+徽标 / 信息行 / 操作按钮 / 进度条 / 折叠明细。
    下载进度（``progress_value`` 信号）驱动真进度条——不展开也看得见（用户拍板
    的包行进度要求的卡片化落地）。
    """

    def __init__(self, title: str, badge: str, info: str, *,
                 preview: QPixmap | None = None, parent=None):
        super().__init__(parent)
        self.setObjectName("settingsCard")
        outer = QHBoxLayout(self)
        outer.setContentsMargins(14, 12, 14, 12)
        outer.setSpacing(12)
        preview_label = QLabel(self)
        preview_label.setFixedSize(96, 54)
        if preview is not None:
            preview_label.setPixmap(preview)
        else:
            preview_label.setText("无预览")
            preview_label.setObjectName("settingHint")
            preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        outer.addWidget(preview_label, 0, Qt.AlignmentFlag.AlignTop)

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(4)
        head = QHBoxLayout()
        title_label = QLabel(title, self)
        title_label.setObjectName("settingLabel")
        head.addWidget(title_label, 1)
        badge_label = QLabel(badge, self)
        badge_label.setObjectName("settingHint")
        head.addWidget(badge_label, 0, Qt.AlignmentFlag.AlignRight)
        right.addLayout(head)
        self._info = QLabel(info, self)
        self._info.setObjectName("settingHint")
        self._info.setWordWrap(True)
        right.addWidget(self._info)
        self._actions = QHBoxLayout()
        self._actions.setSpacing(8)
        right.addLayout(self._actions)
        self._bar = QProgressBar(self)
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setVisible(False)
        right.addWidget(self._bar)
        self._extra = QVBoxLayout()
        self._extra.setContentsMargins(0, 0, 0, 0)
        right.addLayout(self._extra)
        outer.addLayout(right, 1)

    def add_action(self, widget: QWidget) -> None:
        self._actions.addWidget(widget)

    def add_extra(self, widget: QWidget) -> None:
        self._extra.addWidget(widget)

    def set_progress(self, got: int, total: int) -> None:
        """数值进度（0..total）：下载中显示进度条，其它时刻藏起来。"""
        if total > 0 and 0 <= got < total:
            self._bar.setVisible(True)
            self._bar.setValue(min(99, got * 100 // max(1, total)))
        else:
            self._bar.setVisible(False)

    def hide_progress(self) -> None:
        self._bar.setVisible(False)

    def set_info(self, text: str) -> None:
        self._info.setText(text)


def _safe_card_done(card: _PackCard, static_hint: str, text: str, ok: bool) -> None:
    """下载收尾写卡片：卡片可能已随 _rerender 被 deleteLater（P1 复核），
    与 _RegistryLoader._emit 同纪律——死了就丢，重建的新卡自有正确状态。"""
    try:
        card.hide_progress()
        card.set_info(static_hint if ok else text)
    except RuntimeError:
        pass


#: 台账里的任务名前缀：批量下载与单件下载分开，日志里能直接看出是哪一个。
JOB_PREFIX_ALL = "pack-dl-all-"
JOB_PREFIX_PART = "pack-dl-"


class _DownloadJobs:
    """页面持有的下载任务台账：关窗时**取消 + 有界等待 + timed_out 记账**。

    为什么需要它（B4）：下载线程是 daemon 线程，关掉设置窗时既没人取消、也没人
    等它——worker 会继续往 ``.part`` 写，下完还会 ``install_part`` 并 emit 到已经
    析构的卡片上（``RuntimeError`` 被吞掉），用户看到的是"关窗之后素材自己变了"。
    设置进程退出时更是直接砍在写盘/改名中间。

    口径（与关闭动作同步执行，只收口一次）：

    - **真正的取消**：调每个任务自己的 ``cancel()``（worker 逐块检查它，置位后
      抛 :class:`pet.pack_download.DownloadCancelled`，半成品保留供续传）；
    - **有界等待**：所有任务共用一份 deadline，每个线程以"剩余预算"为上限 join；
    - **如实记账**：到点还活着的计进 ``timed_out``，写一条 warning 并留在
      ``report`` 里——不许静默吞掉，也不许当成"已完成"。
    """

    #: 关窗时最多等多久（写盘/校验中的一次收尾）。
    SHUTDOWN_TIMEOUT = 3.0

    def __init__(self) -> None:
        self._lock = threading.RLock()
        #: name -> (thread, cancel)
        self._jobs: dict = {}
        #: 最后一次收口的台账（关窗时写给日志/诊断；``None`` = 还没收口）
        self.report: dict | None = None

    def track(self, name: str, thread: threading.Thread, cancel) -> None:
        with self._lock:
            self._jobs[str(name)] = (thread, cancel)

    def forget(self, name: str) -> None:
        with self._lock:
            self._jobs.pop(str(name), None)

    def active(self) -> tuple:
        with self._lock:
            return tuple(self._jobs)

    def cancel_all(self) -> int:
        with self._lock:
            jobs = list(self._jobs.values())
        cancelled = 0
        for _thread, cancel in jobs:
            try:
                if callable(cancel):
                    cancel()
                cancelled += 1
            except Exception:      # noqa: BLE001 - 取消失败不许挡住其它任务
                logging.getLogger(__name__).debug('下载任务取消失败', exc_info=True)
        return cancelled

    def shutdown(self, timeout: float | None = None) -> dict:
        """取消全部任务并**有界**等它们收尾；返回台账（重复调用返回同一份）。"""
        if self.report is not None:
            return self.report
        with self._lock:
            jobs = list(self._jobs.items())
        cancelled = self.cancel_all()
        limit = self.SHUTDOWN_TIMEOUT if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + limit
        finished = 0
        timed_out = 0
        for name, (thread, _cancel) in jobs:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(remaining)
            if thread.is_alive():
                timed_out += 1
            else:
                finished += 1
                self.forget(name)
        report = {"total": len(jobs), "cancelled": cancelled,
                  "finished": finished, "timed_out": timed_out,
                  "timeout": limit}
        self.report = report
        if timed_out:
            logging.getLogger(__name__).warning(
                '关闭窗口时 %d/%d 个下载任务未在上限 %.1fs 内收尾（timed_out）：%s',
                timed_out, len(jobs), limit,
                [name for name in self.active()] or '')
        return report


def _bind_download_lifecycle(dialog, content, jobs: _DownloadJobs) -> None:
    """关窗（对话框 ``finished``）或页面被销毁时收口下载任务。

    ``finished`` 是**唯一**的关窗信号：QDialog 的 accept/reject/X/Esc 都会走到它，
    而页签切换不会——切个标签页不该把用户正在下的素材取消掉。没有对话框句柄
    （``build_section()``）时退到 ``destroyed``（页面被真正销毁那一刻）。
    """
    finished = getattr(dialog, "finished", None)
    if finished is not None and hasattr(finished, "connect"):
        finished.connect(lambda *_args: jobs.shutdown())
        return
    destroyed = getattr(content, "destroyed", None)
    if destroyed is not None and hasattr(destroyed, "connect"):
        destroyed.connect(lambda *_args: jobs.shutdown())


#: 下载线程投回的四种结局（载荷里只有纯数据；控件按种类在 GUI 线程发货）。
KIND_PROGRESS = "progress"
KIND_PART_TEXT = "part-text"
KIND_DONE = "done"
KIND_PAUSED = "paused"

#: 下载线程的「结局落点」（`offthread.ResultPort` / `deliver`）住在
#: `pet/assistant/offthread.py`——那是这套 worker→GUI 投递形状的**唯一实现**，本页不复制
#: 第二份。但 no-chat 变体（`--exclude-module pet.assistant`）整包不带它：模块层 import
#: 会让设置页一进去就 `ModuleNotFoundError`（2026-12-11 打包冒烟 `--settings` 就崩在
#: 桌宠 → 角色与素材 的装配上）。所以只在**用到时**取；取不到就由下载器置灰并说明。
_ASSISTANT_PACKAGE = "pet.assistant"


def _offthread():
    """→ `pet.assistant.offthread`，或 None（本变体不含助手）。**只在 GUI 线程调用**。

    只吞「这个变体没有助手」这一件事：模块名必须**精确**等于 `pet.assistant`。
    `pet.assistant` 在而 `offthread` 不在（改名 / 拆分 / 内部导入失败）是真缺陷，
    必须原样抛出去，不能被当成变体差异吞掉。
    """
    try:
        from .assistant import offthread
    except ModuleNotFoundError as exc:
        if str(getattr(exc, "name", "") or "") != _ASSISTANT_PACKAGE:
            raise
        return None
    return offthread


#: 本变体不含助手组件时的说明：下载要靠 `offthread.ResultPort` 把进度与结局投回 GUI
#: 线程，没有它就不起线程（与其让按钮点了没反应，不如当场说清楚）。手动安装不受影响。
_NO_DELIVERY_HINT = (
    "这个版本不含下载所需的组件（投递落点住在肥鱼助手里），分件下载不可用；"
    "可以用下面的「从文件安装」手动装素材包")


def _require_free_space(target: Path, need: int) -> None:
    """worker：磁盘不足预检——几百 MB 的东西下到一半才发现放不下是最差的失败方式。"""
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < need:
        raise pd.DownloadError(
            f"磁盘空间不足：约需 {need // 1048576} MB，剩余 {free // 1048576} MB")


def _raise_if_cancelled(cancel) -> None:
    """worker：用户按了暂停 → 独立的终态（不是失败，断点保留供续传）。"""
    if cancel.is_set():
        raise pd.DownloadCancelled("已暂停（断点已保留）")


def _install_and_drop(archive: Path, target: Path) -> None:
    """worker：安装一个下好的分件，然后删掉压缩包（删不掉不算失败）。"""
    pd.install_part(archive, target)
    try:
        archive.unlink()
    except OSError:
        pass


def _poster(offthread, port):
    """GUI 线程：把「落点 + 记号句柄」绑成 worker 侧唯一的投递口 ``post(payload, what=)``。

    线程帧里因此只有一个纯函数（无绑定属主、无 QObject），而 ``offthread`` 只在 GUI 线程
    被摸一次——worker 自己一次 import 都不做（`pet/assistant/heavy_imports.py` 记的那族
    崩溃就是"导入发生在快线程"）。

    本变体不含助手（`_offthread()` → None）时返回 None：落点不存在，投递口也就没有，
    下载器根本不会起线程（见 `_BatchDownloader._start` / `_Downloader._start`）。
    """
    if offthread is None or port is None:
        return None

    def post(payload, *, what: str) -> bool:
        return offthread.deliver(port, payload, what=what)

    return post


def _post_bytes(post, got, total) -> None:
    """worker：一次字节进度（文字由 GUI 侧从这两个数出，只此一份格式）。"""
    post((KIND_PROGRESS, (got, total)), what="下载进度")


def _batch_download_offthread(parts, target: Path, cancel, post, name: str, jobs) -> None:
    """worker：「一键下载全部」——把缺的分件逐个下完，进度与结局都投回 GUI 线程。

    线程帧里只有分件表、目标目录、一个 `Event`、一个投递口和纯 Python 的岗位台账
    （`_DownloadJobs` 自带锁）：**控件一个字节都不进线程**。旧形状是
    `Thread(target=self._run)`：控件在下载在飞时被拆掉，Python 壳仍挂在 worker 帧上，
    最后一次释放（C++ 析构）就落在非 GUI 线程（`pet/qt_delivery.py` 记的那族 AV）。
    """
    try:
        missing = [p for p in parts
                   if p.name not in _installed_part_names_anywhere(target)]
        if not missing:
            post((KIND_DONE, ("已是全部安装状态", True)), what="下载结局")
            return
        _require_free_space(
            target,
            sum(p.bytes for p in missing)
            + int(sum((p.unpacked_bytes or p.bytes) for p in missing) * 1.2))
        for index, part in enumerate(missing, 1):
            post((KIND_PART_TEXT,
                  f"下载 {part.name}（{index}/{len(missing)}，{_fmt_mb(part.bytes)}）…"),
                 what="下载进度")
            archive = pd.download_part(part, target, cancel=cancel.is_set,
                                       progress=partial(_post_bytes, post))
            _raise_if_cancelled(cancel)
            _install_and_drop(archive, target)
        post((KIND_DONE, ("全部已安装，重启后生效", True)), what="下载结局")
    except pd.DownloadCancelled as exc:
        post((KIND_PAUSED, str(exc) or "已暂停（断点已保留）"), what="下载结局")
    except Exception as exc:      # noqa: BLE001 - 失败要显示给用户
        post((KIND_DONE, (f"失败：{_friendly_error(exc)}", False)), what="下载结局")
    finally:
        if jobs is not None:
            jobs.forget(name)


def _part_download_offthread(part, target: Path, cancel, post, name: str, jobs) -> None:
    """worker：下一个分件（下载 + 安装）——与「一键下载全部」同一套纪律。"""
    try:
        # 压缩包 + 解包余量（清单带 unpacked_bytes 时按真实解包体积 +20%）
        _require_free_space(
            target, part.bytes + int((part.unpacked_bytes or part.bytes) * 1.2))
        archive = pd.download_part(part, target, cancel=cancel.is_set,
                                   progress=partial(_post_bytes, post))
        _raise_if_cancelled(cancel)
        _install_and_drop(archive, target)
        # 重启生效：装完只改磁盘与指针，播放进程下次启动时校验并应用
        post((KIND_DONE, ("已安装，重启后生效", True)), what="下载结局")
    except pd.DownloadCancelled as exc:
        post((KIND_PAUSED, str(exc) or "已暂停（断点已保留）"), what="下载结局")
    except Exception as exc:      # noqa: BLE001 - 失败要显示给用户
        post((KIND_DONE, (f"失败：{_friendly_error(exc)}", False)), what="下载结局")
    finally:
        if jobs is not None:
            jobs.forget(name)


class _BatchDownloader(QWidget):
    """「一键下载全部」：把缺的分件逐个下完（后台线程，进度经投递口回主线程）。

    与 ``_Downloader`` 同一纪律：绝不在 GUI 线程下载/解压；装完由
    ``on_installed``（重建已安装区块）与 ``on_changed``（重铺清单行）收尾。
    """

    done = Signal(str, bool)
    progressed = Signal(str)
    #: 数值进度（got, total）：卡片进度条用，与文字进度同一次采样发出。
    progress_value = Signal(object, object)
    #: 用户暂停（独立终态；当前分件的断点保留，已装完的分件不重复下载）
    paused = Signal(str)

    def __init__(self, pack, parts, target_dir: Path, parent=None, *,
                 on_installed=None, on_changed=None, jobs=None):
        super().__init__(parent)
        self._pack = pack
        self._parts = list(parts)
        self._target = target_dir
        self._on_installed = on_installed
        self._on_changed = on_changed
        self._jobs = jobs
        self._thread: threading.Thread | None = None
        #: 取消标记是**纯 Python 的 Event**：worker 逐块读它，不需要回头问控件。
        self._cancel = threading.Event()
        self._state = "idle"
        #: 结局落点：worker 只拿它的记号句柄（强引用在 GUI 侧登记表），
        #: 卡片被重建/销毁时那一投由 `offthread.deliver` 记一句再丢。
        #: no-chat 变体没有 `pet.assistant`（`_offthread()` → None）：落点不存在，
        #: 于是这个下载器置灰并如实说明（手动安装不依赖它）。
        offthread = _offthread()
        self._port = None if offthread is None else offthread.ResultPort(self)
        if self._port is not None:
            self._port.posted.connect(self._on_posted)
        #: worker 侧唯一的投递口（本变体没有助手时是 None，见 `_poster`）。
        self._post = _poster(offthread, None if self._port is None else self._port.port())
        total = sum(p.bytes for p in self._parts)
        self._idle_label = f"一键下载全部（{_fmt_mb(total)}）"
        self._btn = QPushButton(self._idle_label, self)
        self._btn.clicked.connect(self._start)
        if self._port is None:
            self._btn.setEnabled(False)
            self._btn.setToolTip(_NO_DELIVERY_HINT)
        self._status = QLabel("", self)
        self._status.setObjectName("settingHint")
        self.done.connect(self._on_done)
        self.paused.connect(self._on_paused)
        self.progressed.connect(self._status.setText)

    def button(self) -> QPushButton:
        return self._btn

    def status(self) -> QLabel:
        return self._status

    def _start(self) -> None:
        if self._port is None:
            # 本变体不含助手组件：没有投递落点，起来也无处汇报 → 不起线程（按钮本就置灰）
            self._status.setText(_NO_DELIVERY_HINT)
            return
        if self._state == "downloading":
            # 同一个按钮兼作「暂停」：当前分件的中断由 download_part 的 cancel 接住
            self._cancel.set()
            self._status.setText("正在暂停…（当前分件的断点会保留）")
            return
        self._cancel.clear()
        self._state = "downloading"
        self._btn.setText("暂停")
        self._btn.setEnabled(True)
        name = JOB_PREFIX_ALL + self._pack.id
        self._thread = threading.Thread(
            target=_batch_download_offthread,
            args=(self._parts, self._target, self._cancel, self._post, name, self._jobs),
            daemon=True, name=name)
        if self._jobs is not None:
            self._jobs.track(name, self._thread, self.cancel)
        self._thread.start()

    def cancel(self) -> None:
        """取消这一批：worker 逐块检查这个标记，半成品保留供下次续传。"""
        self._cancel.set()

    def wait(self, timeout: float) -> bool:
        """有界等待 worker 收尾；``False`` = 到点还活着（调用方如实记 ``timed_out``）。"""
        thread = self._thread
        if thread is None:
            return True
        thread.join(max(0.0, float(timeout)))
        return not thread.is_alive()

    def _on_posted(self, payload) -> None:
        """GUI 线程：worker 投回的一种结局（载荷只有纯数据）。"""
        try:
            kind, value = payload
        except (TypeError, ValueError):
            return
        if kind == KIND_PROGRESS:
            got, total = value
            self.progress_value.emit(got, total)
        elif kind == KIND_PART_TEXT:
            self.progressed.emit(str(value))
        elif kind == KIND_PAUSED:
            self.paused.emit(str(value))
        elif kind == KIND_DONE:
            text, ok = value
            self.done.emit(str(text), bool(ok))

    def _on_paused(self, text: str) -> None:
        self._state = "paused"
        self._thread = None
        try:
            self._status.setText(text)
            self._btn.setText("继续下载")
            self._btn.setEnabled(True)
        except RuntimeError:
            pass

    def _on_done(self, text: str, ok: bool) -> None:
        # 按钮/状态标签可能已随卡片重建被删（逻辑对象活着、可见对象死了）：
        # 与 _RegistryLoader._emit 同纪律，死了就丢，_rerender 会重建出新状态。
        self._state = "done" if ok else "failed"
        self._thread = None
        try:
            self._status.setText(text)
            self._btn.setText(self._idle_label if ok else "重试")
            self._btn.setEnabled(not ok)
        except RuntimeError:
            pass
        if ok:
            for cb in (self._on_installed, self._on_changed):
                if cb is not None:
                    try:
                        cb()
                    except Exception:      # noqa: BLE001 - 刷新失败不改下载结果
                        logging.getLogger(__name__).debug('装完刷新失败', exc_info=True)


class _Downloader(QWidget):
    """一个分件一行：名字 + 体积 + 进度/结果。下载跑在后台线程。"""

    done = Signal(str, bool)
    #: 进度也必须经 signal 回主线程——在 worker 线程里直接 setText 是跨线程碰
    #: QWidget（Qt 不允许，轻则警告重则崩）。
    progressed = Signal(str)
    #: 数值进度（got, total）：卡片进度条用。
    progress_value = Signal(object, object)
    #: 用户暂停（独立终态：不是失败、不删断点）
    paused = Signal(str)

    def __init__(self, part: pd.Part, target_dir: Path, parent=None, *,
                 on_installed=None, on_changed=None, jobs=None):
        super().__init__(parent)
        self._part = part
        self._target = target_dir
        self._on_installed = on_installed
        self._on_changed = on_changed
        self._jobs = jobs
        self._thread: threading.Thread | None = None
        #: 取消标记是**纯 Python 的 Event**：worker 逐块读它，不回头问控件。
        self._cancel = threading.Event()
        self._state = "idle"      # idle / downloading / paused / failed / done
        #: 结局落点：worker 只拿它的记号句柄（强引用在 GUI 侧登记表）。
        #: no-chat 变体没有 `pet.assistant`（`_offthread()` → None）：不造落点、按钮置灰。
        offthread = _offthread()
        self._port = None if offthread is None else offthread.ResultPort(self)
        if self._port is not None:
            self._port.posted.connect(self._on_posted)
        #: worker 侧唯一的投递口（本变体没有助手时是 None，见 `_poster`）。
        self._post = _poster(offthread, None if self._port is None else self._port.port())
        self._btn = QPushButton(f"下载 {part.name}（{_fmt_mb(part.bytes)}）", self)
        self._btn.clicked.connect(self._start)
        if self._port is None:
            self._btn.setEnabled(False)
            self._btn.setToolTip(_NO_DELIVERY_HINT)
        self._status = QLabel("", self)
        self._status.setObjectName("settingHint")
        self.done.connect(self._on_done)
        self.paused.connect(self._on_paused)
        self.progressed.connect(self._status.setText)

    def button(self) -> QPushButton:
        return self._btn

    def status(self) -> QLabel:
        return self._status

    def _start(self) -> None:
        if self._port is None:
            # 本变体不含助手组件：没有投递落点，起来也无处汇报 → 不起线程（按钮本就置灰）
            self._status.setText(_NO_DELIVERY_HINT)
            return
        if self._state == "downloading":
            # 同一个按钮兼作「暂停」：worker 逐块检查这个标记，半成品留着
            self._cancel.set()
            self._status.setText("正在暂停…（断点会保留）")
            return
        self._cancel.clear()
        self._state = "downloading"
        self._btn.setText("暂停")
        self._btn.setEnabled(True)
        self._status.setText("下载中…")
        name = JOB_PREFIX_PART + self._part.name
        self._thread = threading.Thread(
            target=_part_download_offthread,
            args=(self._part, self._target, self._cancel, self._post, name, self._jobs),
            daemon=True, name=name)
        if self._jobs is not None:
            self._jobs.track(name, self._thread, self.cancel)
        self._thread.start()

    def cancel(self) -> None:
        """取消这一个分件：worker 逐块检查这个标记，半成品保留供下次续传。"""
        self._cancel.set()

    def wait(self, timeout: float) -> bool:
        """有界等待 worker 收尾；``False`` = 到点还活着（调用方如实记 ``timed_out``）。"""
        thread = self._thread
        if thread is None:
            return True
        thread.join(max(0.0, float(timeout)))
        return not thread.is_alive()

    def _on_posted(self, payload) -> None:
        """GUI 线程：worker 投回的一种结局（载荷只有纯数据）。

        进度文字在这里从两个字节数出——旧实现是在 worker 里拼好再 emit 的，那一下
        就得碰控件自己的信号；这里只有一份格式，worker 侧一个格式串都不留。
        """
        try:
            kind, value = payload
        except (TypeError, ValueError):
            return
        if kind == KIND_PROGRESS:
            got, total = value
            self.progress_value.emit(got, total)
            self.progressed.emit(
                f"下载中 {got // 1048576}/{total // 1048576} MB"
                f"（{got * 100 // max(1, total)}%）")
        elif kind == KIND_PAUSED:
            self.paused.emit(str(value))
        elif kind == KIND_DONE:
            text, ok = value
            self.done.emit(str(text), bool(ok))

    def _on_paused(self, text: str) -> None:
        self._state = "paused"
        self._thread = None
        try:
            self._status.setText(text)
            self._btn.setText("继续下载")
            self._btn.setEnabled(True)
        except RuntimeError:
            pass

    def _on_done(self, text: str, ok: bool) -> None:
        # 按钮/状态标签可能已随卡片重建被删（逻辑对象活着、可见对象死了）：
        # 与 _RegistryLoader._emit 同纪律，死了就丢，_rerender 会重建出新状态。
        self._state = "done" if ok else "failed"
        self._thread = None
        try:
            self._status.setText(text)
            self._btn.setText("已安装" if ok else "重试")
            self._btn.setEnabled(not ok)
        except RuntimeError:
            pass
        if ok:
            for cb in (self._on_installed, self._on_changed):
                if cb is not None:
                    try:
                        cb()
                    except Exception:      # noqa: BLE001 - 刷新失败不改下载结果
                        logging.getLogger(__name__).debug('装完刷新失败', exc_info=True)


#: 注册表响应体积上限：无上限 `read()` 会被一个坏源拖住（也可能吃满内存）。
#: 注册表是几 KB 的清单，1 MiB 已经非常宽松（终审第四轮 B12）。
MAX_REGISTRY_BYTES = 1024 * 1024


def _fetch_registry_text(url: str) -> str:
    """取注册表正文（**限体积 + 来源白名单**）。超限直接报错，不做"截断后解析"。

    清单地址也要过可信 URL 校验（终审：清单是整个信任链的根，不能什么 URL
    都 urlopen）——官方默认地址与 ``PET_PACK_REGISTRY`` 覆盖都必须 https 且
    主机在白名单里。
    """
    if not _trusted_https_url(url):
        raise ValueError(f"清单地址不在可信白名单（必须 https + 官方主机）: {url}")
    from .pack_download import trusted_urlopen
    with trusted_urlopen(url, timeout=20) as resp:      # noqa: S310 - 已过白名单+逐跳校验
        raw = resp.read(MAX_REGISTRY_BYTES + 1)
    if len(raw) > MAX_REGISTRY_BYTES:
        raise ValueError(f"注册表超过体积上限 {MAX_REGISTRY_BYTES} 字节")
    return raw.decode("utf-8")


def _registry_parts(urls) -> list[tuple[pd.Pack, pd.Part]]:
    """按序拉注册表并摊平成 (pack, part) 列表；全部失败抛最后一个错误。

    拉取、JSON 解码、结构校验（``parse_registry``）都在**同一个逐源尝试边界**
    里（P2：第一个源返回合法 JSON 但清单结构不合法时，不许就此放弃镜像组——
    换下一个源，全灭才报错）。
    """
    last: Exception | None = None
    for url in urls:
        try:
            data = json.loads(_fetch_registry_text(url))
            out: list[tuple[pd.Pack, pd.Part]] = []
            for pack in pd.parse_registry(data):
                for part in pack.parts:
                    out.append((pack, part))
            return out
        except Exception as exc:      # noqa: BLE001 - 换下一个镜像
            last = exc
            continue
    raise ValueError(str(last) if last else "没有可用的清单地址")


class _RegistryLoader(QObject):
    """注册表**后台拉取**（终审 B12：设置页构造时同步联网会卡住整个窗口）。"""

    loaded = Signal(object)      # list[(pack, part)]
    failed = Signal(str)

    def __init__(self, urls, parent=None):
        super().__init__(parent)
        self._urls = list(urls)

    def start(self) -> None:
        threading.Thread(target=self._run, daemon=True, name="pack-registry").start()

    def _run(self) -> None:
        try:
            entries = _registry_parts(self._urls)
        except Exception as exc:      # noqa: BLE001 - 失败要显示给用户
            self._emit(self.failed, str(exc))
            return
        self._emit(self.loaded, entries)

    @staticmethod
    def _emit(signal, payload) -> None:
        """设置页可能已经关了：对象已析构时 emit 会抛 RuntimeError（线程里无法被
        pytest 捕获，会报未处理线程异常）。这里按"没人收就丢掉"处理。"""
        try:
            signal.emit(payload)
        except RuntimeError:
            pass


class _DownloadSection(QObject):
    """「可下载」区块的数据驱动（后台拉清单 → 换行，远端 ∪ 本地合并视图）。

    **外壳（``SettingsSection("可下载")``）必须是域内容布局的直接块**——设置页
    指南与跳转条的覆盖测试只穿透普通容器层，把外壳藏进自定义 QWidget 里会让
    「可下载」在装配里"消失"（stale 检查实测抓到过）。换行只换块的内容，
    不换它在布局里的位置。
    """

    def __init__(self, urls, layout: QVBoxLayout, content: QWidget, *,
                 on_installed=None, on_registry=None, jobs=None):
        super().__init__(content)
        self._layout = layout
        self._content = content
        self._on_installed = on_installed
        self._on_registry = on_registry
        #: 下载任务台账（关窗时取消 + 有界等待 + timed_out 记账）
        self._jobs = jobs
        self._section = SettingsSection("可下载", [
            _InfoRow(content, "正在拉取角色包列表…", "网络慢或源不可达时不会卡住设置页"),
        ], content)
        layout.addWidget(self._section)
        self._loader = _RegistryLoader(urls, self)
        self._loader.loaded.connect(self._on_loaded)
        self._loader.failed.connect(self._on_failed)
        self._loader.start()

    def _replace(self, title: str, rows) -> None:
        idx = self._layout.indexOf(self._section)
        self._layout.removeWidget(self._section)
        self._section.deleteLater()
        self._section = SettingsSection(title, rows, self._content)
        self._layout.insertWidget(max(0, idx), self._section)

    def _location_row(self) -> _InfoRow:
        """「装到哪」：几个 GB 的素材会下到哪个目录，必须写在下载按钮旁边。

        用户反馈（设置页下载默认落到 C 盘）：目录判定早已改成优先程序目录，但
        页面上只有「暂无已安装的角色包」空态提过这件事——已经装了素材的老用户
        （正是提这条反馈的人）看见的只有一排下载按钮，落到哪全靠猜；装在
        ``Program Files`` 下（程序目录写不进去 → 回落用户数据目录）的人更要在
        下完几个 GB 之后才发现素材进了 C 盘。文案只取 ``install_location_hint()``
        （单一真相，不在这里另算一遍根，回落原因也随它一起显示）。
        """
        return _InfoRow(self._content, "装到哪", install_location_hint())

    def _local_install_widgets(self) -> list:
        """「从本地文件安装…」行（断网/镜像站手动下载的 zip 也能装）。

        联网清单加载失败时这行也必须在——手动安装本来就不依赖清单。
        """
        li = _LocalInstaller(self._content, on_installed=self._on_installed,
                             on_changed=self._rerender)
        return [_InfoRow(self._content, "手动下载的分件",
                         "从本地 zip 文件安装（文件名需与发布页一致）",
                         control=li.button()), li.status()]

    def _on_loaded(self, entries) -> None:
        if not entries:
            self._replace("可下载", [
                self._location_row(),
                _InfoRow(self._content, "下载源里暂无分件", "确认来源地址指向的是角色包注册表"),
                *self._local_install_widgets()])
            return
        self._entries = entries
        by_pack: dict = {}
        for pack, part in entries:
            by_pack.setdefault(pack, []).append(part)
        if self._on_registry is not None:
            try:
                self._on_registry(list(by_pack))
            except Exception:      # noqa: BLE001 - 更新徽标失败不许影响下载区
                logging.getLogger(__name__).debug('更新提示刷新失败', exc_info=True)
        rows = []
        for pack, parts in by_pack.items():
            # 落点跟「这套装在哪」走，不是一律写进写入根：同一套已经装在旧位置的
            # 情况下补装分件，只往写入根写会把一套拆成两个目录（见同名函数）。
            target = pack_install_target(pack.id, pack.folder_name())
            label = _quality_label(pack.canvas)
            if not app_supports(pack.app_min):
                # 不兼容的包**显示但置灰**（终审：不许假装它不存在）
                rows.append(_InfoRow(
                    self._content,
                    f"{label}角色包 · {pack.version}（{pack.canvas[0]}×{pack.canvas[1]}）",
                    f"需要应用 ≥ {pack.app_min} 才能使用，请先升级应用"))
                continue
            if pack_runtime.is_delete_requested(target):
                # 已安排删除的包不许再下载/更新：装进去的东西会在下次启动被整个删掉。
                rows.append(_InfoRow(
                    self._content,
                    f"{label}角色包 · {pack.version}（{pack.canvas[0]}×{pack.canvas[1]}）",
                    "这套已安排删除（下次启动生效）：先在上面的「已安装」里取消删除，"
                    "再来下载或更新"))
                continue
            installed = _installed_part_names_anywhere(target)
            active = _is_active(target)
            total = sum(p.bytes for p in parts)
            badge = (_BADGE_ACTIVE if active
                     else _badge_installed(len(installed), len(parts)) if installed
                     else _BADGE_NONE)
            static_hint = f"已装 {len(installed)}/{len(parts)} 个分件 · 共 {_fmt_mb(total)}"
            card = _PackCard(f"{label}角色包 · {pack.version}", badge, static_hint,
                             preview=_preview_pixmap(target), parent=self._content)
            batch = _BatchDownloader(pack, parts, target, self._content,
                                     on_installed=self._on_installed,
                                     on_changed=self._rerender, jobs=self._jobs)
            card.add_action(batch.button())
            batch.progressed.connect(card.set_info)
            batch.progress_value.connect(card.set_progress)
            batch.done.connect(
                lambda text, ok, c=card, s=static_hint: _safe_card_done(c, s, text, ok))
            group = CollapsibleGroup(
                f"分件明细（{len(parts)} 个）", self._content, expanded=False,
                description="每个分件单独下载，断点续传；装完重启后生效。")
            for part in parts:
                if part.name in installed:
                    group.body_layout.addWidget(
                        _InfoRow(group.body, f"{part.name}（{_fmt_mb(part.bytes)}）",
                                 "已安装，重启后生效"))
                    continue
                # 任务对象必须挂在长寿的 content 上（P1：_rerender 会 deleteLater
                # 整棵卡片树；挂在 group.body 下的下载器会被一起删掉，worker 线程
                # 随后 emit 直接 RuntimeError——并发下载时先完成的弄死后完成的）。
                # 按钮/状态标签交给布局随便重挂父（卡片没了会重建），逻辑对象不死。
                dl = _Downloader(part, target, self._content,
                                 on_installed=self._on_installed,
                                 on_changed=self._rerender, jobs=self._jobs)
                dl.progress_value.connect(card.set_progress)
                dl.done.connect(
                    lambda text, ok, c=card, s=static_hint: _safe_card_done(c, s, text, ok))
                group.body_layout.addWidget(
                    _InfoRow(group.body, part.name, "", control=dl.button()))
                group.body_layout.addWidget(dl.status())
            card.add_extra(group)
            rows.append(card)
        rows.extend(self._local_install_widgets())
        self._replace("可下载", [self._location_row(), *rows])

    def _rerender(self) -> None:
        """装完一批后重铺清单行（分件状态 未下载 → 已安装）。"""
        entries = getattr(self, "_entries", None)
        if entries:
            self._on_loaded(entries)

    def _on_failed(self, message: str) -> None:
        # 说人话（终审：离线不许写成"已是最新"；原始错误进日志，不甩给用户）：
        # 清单加载失败 ≠ 素材坏了——已安装的照常可用，手动安装也不依赖清单。
        logging.getLogger(__name__).info('角色包清单拉取失败: %s', message)
        self._replace("可下载", [
            _InfoRow(self._content, "暂时拉不到素材清单",
                     "网络不通或清单还没发布；已安装的素材不受影响。"),
            self._location_row(),
            *self._local_install_widgets()])


def _installed_part_names(target: Path) -> set[str]:
    """该版本目录里**真正装好**的分件名。

    不只看索引的 parts 列表（终审：删掉一段素材后索引还在，若仍显示"已安装"
    且不给下载按钮，用户就失去了重下修复的入口）——该分件声明的 clip 目录
    有一个不在盘上，就按未安装处理（页面会给下载按钮）。
    """
    try:
        doc = json.loads((target / "character.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(doc, dict):
        return set()
    parts = doc.get("parts")
    if not isinstance(parts, list):
        return set()
    clip_parts: dict[str, list[str]] = {}
    clips = doc.get("clips")
    if isinstance(clips, list):
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            part, rel = clip.get("part", "core"), clip.get("dir")
            if isinstance(rel, str):
                clip_parts.setdefault(str(part), []).append(rel)
    out: set[str] = set()
    for part in parts:
        part = str(part)
        dirs = clip_parts.get(part)
        if dirs is None:
            continue                      # 索引里没有这个分件的 clip，按未装
        if all((target / d).is_dir() for d in dirs):
            out.add(part)
    return out


def _installed_part_names_anywhere(target: Path) -> set[str]:
    """同 ``<id>/<版本>`` 在**任意**角色根里已经装好的分件（并集）。

    为什么不能只看写入根：写入根从用户数据目录改到程序目录之后，老用户的包还躺在
    旧根里——只查写入根会把"7 个分件全装好"显示成"0/7"，然后请用户再下 1.4 GB
    （实机就是这么显示的）。判定口径与单根版本一致：分件声明的 clip 目录真的在盘上
    才算装好。
    """
    out: set[str] = set()
    seen: set[str] = set()
    candidates = [Path(target)]
    for root in pack_runtime.install_roots():
        candidates.append(Path(root) / target.parent.name / target.name)
    for candidate in candidates:
        try:
            key = str(candidate.resolve())
        except (OSError, RuntimeError, ValueError):
            key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        out |= _installed_part_names(candidate)
    return out


def pack_install_target(character_id: str, folder: str) -> Path:
    """``<id>/<版本>`` 该落到哪个角色根（**这套装过的根优先**）。

    写入根是 :func:`characters_root`，但 ``<id>/<版本>`` 是**一套素材的身份**，
    不是一次安装动作的产物：这套已经装在旧位置（写入根从用户数据目录改到程序
    目录之前装的）时，把补装的分件写进写入根会把一套拆成两个目录——两处各一份
    ``character.json``、谁都不算装全（新目录只有刚下的那段，``core`` 不闭环；旧
    目录缺那段），设置页会把它列成两个包，卡片预览读的也是写入根那个空目录。

    所以判据是"这套装过的地方"：只有没装过才用写入根。已经拆开的历史现场（两个
    根都有）按「当前启用 > 已装分件多 > 写入根」挑一处，后续补装都落在那儿，至少
    不再继续分叉（想合并成一处仍按页面提示手工搬目录）。
    """
    cid = str(character_id)
    name = str(folder)
    write_root = Path(characters_root())
    candidates: list[Path] = []
    seen: set[str] = set()
    for root in (write_root, *pack_runtime.install_roots()):
        candidate = Path(root) / cid / name
        # 去重键用**规范化字符串**，不用 ``resolve()``：本函数每次渲染都要对清单里
        # 的每个包调一遍（「可下载」区块逐包算落点），而本机实测 ``resolve()``
        # 0.58ms/次 ×2~3 条候选，整块渲染会因此白等几毫秒。规范化串足够挡住
        # 最常见的重复（写入根也在 install_roots 里、大小写/分隔符写法不同）；
        # junction/短路径两种写法指向同一目录时不去重也无害——两条候选都会
        # ``is_dir()``，走下面的排序分支后选中的仍是那个目录本身。
        key = os.path.normcase(os.path.abspath(str(candidate)))
        if key in seen:
            continue
        seen.add(key)
        candidates.append(candidate)
    existing = [candidate for candidate in candidates if candidate.is_dir()]
    if not existing:
        return candidates[0] if candidates else write_root / cid / name
    if len(existing) == 1:
        return existing[0]

    def _rank(indexed: tuple[int, Path]) -> tuple[int, int, int]:
        index, candidate = indexed
        active = (0 if pack_runtime.active_state(candidate) == pack_runtime.ACTIVE_YES
                  else 1)
        return (active, -len(_installed_part_names(candidate)), index)

    return min(enumerate(existing), key=_rank)[1]


class _InfoRow(QWidget):
    """一行普通信息（标题 + 说明 + 可选右侧控件）。

    **不用 SettingRow**：角色包列表/下载不是「持久化设置项」，套 SettingRow 会被
    「每个设置行必须归属某个域」的契约当成漏登记的设置项。
    """

    def __init__(self, parent, title: str, hint: str, *, control: QWidget | None = None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        head = QLabel(title, self)
        head.setObjectName("settingLabel")
        head.setWordWrap(True)
        layout.addWidget(head)
        self._hint_label: QLabel | None = None
        if hint:
            self._hint_label = QLabel(hint, self)
            self._hint_label.setObjectName("settingHint")
            self._hint_label.setWordWrap(True)
            layout.addWidget(self._hint_label)
        if control is not None:
            layout.addWidget(control)

    def set_hint(self, text: str) -> None:
        """改说明文字（包行下载进度用：不展开分件明细也看得到）。"""
        if self._hint_label is None:
            self._hint_label = QLabel(text, self)
            self._hint_label.setObjectName("settingHint")
            self._hint_label.setWordWrap(True)
            self.layout().insertWidget(1, self._hint_label)
        else:
            self._hint_label.setText(text)


def build_content(dialog=None) -> QWidget:
    """构造「角色与素材」页内容（由设置对话框调用）。"""
    content = QWidget()
    layout = QVBoxLayout(content)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(18)

    # 动作音效那句话扫的配置目录：与播放器同一个真源（对话框自己那份 Config.dir），
    # 不从角色根反推——素材默认装在程序目录时，反推出来的是程序目录而不是配置目录。
    sound_data_dir = getattr(getattr(dialog, "config", None), "dir", None)

    def _installed_section() -> SettingsSection:
        packs = installed_packs()
        pending_rows = pending_deletions()
        residues = [row for row in pending_rows if row.get("residue")]
        updates = holder.get("updates") or {}

        if packs or residues:
            write_root = characters_root()
            rows = []
            for p in packs:
                canvas = p.get("canvas") or [0, 0]
                quality = _quality_label(canvas) if canvas and canvas[0] else p["name"]
                seg = p["folder"].split("-")
                version = seg[0]
                variant = f" · {seg[1]}" if len(seg) >= 3 and seg[1] != "base" else ""
                update_to = updates.get(f"{p['id']}/{p['folder']}")
                pending = bool(p.get("pending_delete"))
                if pending:
                    badge = _BADGE_PENDING_DELETE
                elif p.get("active"):
                    badge = _BADGE_ACTIVE
                elif update_to:
                    badge = _badge_update(update_to)
                else:
                    badge = _BADGE_INSTALLED
                old_place = _is_old_place(p, write_root)
                title = f"{quality}角色包 · {version}{variant}"
                if old_place:
                    # 写着"旧位置"而不是另起一段说明：用户要能一眼分清"这套是以前
                    # 装在用户数据目录里的"和"这套是刚装到程序旁边的"——否则升级后
                    # 会以为素材被复制成了两份。
                    badge = f"{badge} · 旧位置"
                card = _PackCard(title, badge,
                                 f"{p['clips']} 段动画 · 约 {_fmt_mb(p['bytes'])}",
                                 preview=_preview_pixmap(p["path"]), parent=content)
                if old_place and not pending:
                    card.add_extra(_InfoRow(
                        content, "旧位置",
                        f"这套在 {p.get('root')}，是素材改到程序目录之前装的：仍会"
                        f"正常播放，也能在这里停用或安排删除；缺的分件补在它自己"
                        f"这个目录里，不会拆成两份。新装的包会落到 {write_root}。"
                        f"想合并到一处，退出桌宠后把角色目录整个搬过去。"))
                if pending:
                    # 已安排删除：**只剩取消入口**。启用/更新都会跟"下次启动就删掉"
                    # 冲突，所以这两个动作在这里不给（不是藏起来让用户猜，卡片上
                    # 写着状态和下一步）。
                    undo = QPushButton("取消删除")
                    undo.setToolTip("撤掉「下次启动删除」：这套素材保持原样")
                    undo.clicked.connect(
                        lambda _checked=False, path=p["path"], c=card, sec=_refresh_installed:
                        _on_cancel_delete_clicked(path, c, sec))
                    card.add_action(undo)
                    card.add_extra(_InfoRow(
                        content, "已安排删除", "退出桌宠并下次启动后生效；现在取消还来得及"))
                elif p.get("active"):
                    # 启用/停用同一套指针：停用 = 回退内置素材（重启后生效）
                    stop = QPushButton("停用")
                    stop.setToolTip("停用后回退内置素材；已装的角色包不会被删除")
                    stop.clicked.connect(
                        lambda _checked=False, cid=p["id"], btn=stop, c=card:
                        _on_disable_clicked(cid, btn, c))
                    card.add_action(stop)
                else:
                    use = QPushButton("使用这套")
                    use.clicked.connect(
                        lambda _checked=False, path=p["path"], btn=use, c=card:
                        _on_use_clicked(path, btn, c))
                    card.add_action(use)
                    delete = QPushButton("删除")
                    in_use = p.get("in_use") or ""
                    delete.setToolTip(
                        in_use or "删除这套已安装的素材（下载过的分件会一起删掉）")
                    delete.clicked.connect(
                        lambda _checked=False, path=p["path"], c=card, sec=_refresh_installed:
                        _on_delete_clicked(path, c, sec))
                    card.add_action(delete)
                    if p.get("active_unknown"):
                        card.add_extra(_InfoRow(
                            content, "活动指针读不出来",
                            "不确定这套是否正在使用：先点「停用」或修好 active.json，"
                            "再安排删除"))
                    elif in_use:
                        # 主程序在跑（或锁读不出来）只是提示：删除一律安排到下次启动。
                        card.add_extra(_InfoRow(content, in_use,
                                                "确认后写入「下次启动删除」标记，期间可取消"))
                if update_to and not pending:
                    card.add_extra(_InfoRow(
                        content, f"有新版本 {update_to}",
                        "同一角色、同变体、同画质的新包已发布；在下面「可下载」里下载后"
                        "再「使用这套」即可切换（重启生效）。"))
                rows.append(card)
            for row in residues:
                # 残包：没有可用索引（删到一半被打断），installed_packs 里根本没有它。
                # 但它带着「已安排删除」标记 —— 取消入口必须照样在，否则标记就成了
                # UI 上的黑洞（终审 Astra）。
                seg = row["folder"].split("-")
                card = _PackCard(f"角色包残留 · {seg[0]}", _BADGE_PENDING_DELETE,
                                 "只剩残留目录，没有可用的索引（上次删除被中断）",
                                 parent=content)
                undo = QPushButton("取消删除")
                undo.setToolTip("撤掉「下次启动删除」：残留目录保持原样")
                undo.clicked.connect(
                    lambda _checked=False, path=row["path"], c=card, sec=_refresh_installed:
                    _on_cancel_delete_clicked(path, c, sec))
                card.add_action(undo)
                card.add_extra(_InfoRow(content, "已安排删除（残包）",
                                        "下次启动会再次删除；也可以取消删除，"
                                        "但这套已经玩不了，取消后建议重新下载"))
                rows.append(card)
            rows.append(_InfoRow(content, "动作音效", action_sound_status(data_dir=sound_data_dir)))
            return SettingsSection("已安装的角色包", rows, content)
        empty_rows = [
            _InfoRow(content, "暂无已安装的角色包",
                     f"{install_location_hint()}下面的「可下载」里可直接安装。"),
            _InfoRow(content, "动作音效", action_sound_status(data_dir=sound_data_dir)),
        ]
        return SettingsSection("已安装的角色包", empty_rows, content)

    holder: dict = {}

    def _refresh_installed() -> None:
        """装完分件后重建「已安装」区块（闭环：装完当页就能点「使用这套」，
        不用关掉设置页重开——终审第七轮）。"""
        old = holder.get("section")
        idx = layout.indexOf(old) if old is not None else 0
        if old is not None:
            layout.removeWidget(old)
            old.deleteLater()
        holder["section"] = _installed_section()
        layout.insertWidget(max(0, idx), holder["section"])

    def _on_registry(packs) -> None:
        """清单到手后重算「可更新」徽标（更新提示的唯一来源是远端清单）。"""
        holder["updates"] = available_updates(installed_packs(), packs)
        _refresh_installed()

    holder["section"] = _installed_section()
    layout.addWidget(holder["section"])

    # 后台拉取官方清单（jsdelivr 镜像组）：绝不在 GUI 线程联网（终审 B12）。
    # 清单不内置——发新素材包不需要用户更新应用。
    jobs = _DownloadJobs()
    #: 台账挂在页面上：关窗收口的 ``timed_out`` 能在这里被读到（诊断/测试），
    #: 不必去翻日志才知道"关窗时还有几个任务没停"。
    content.download_jobs = jobs
    _bind_download_lifecycle(dialog, content, jobs)
    _DownloadSection(registry_urls(), layout, content, on_installed=_refresh_installed,
                     on_registry=_on_registry, jobs=jobs)

    layout.addStretch(1)
    content.setProperty("contentMaxWidth", 720)
    return content


def build_section(dialog=None) -> QWidget:
    """给「桌宠」域用的一整块内容（与 build_content 同一份数据，供页面装配复用）。"""
    return build_content(dialog)
