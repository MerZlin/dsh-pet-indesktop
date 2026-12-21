"""设置页共用的外链常量：只放 URL 字符串，不做任何网络请求。"""

from __future__ import annotations

REPO_URL = "https://github.com/MerZlin/dsh-pet-indesktop"
QUARK_URL = "https://pan.quark.cn/s/68fc681ae486"
DEEPSEEK_API_URL = "https://platform.deepseek.com/api_keys"
#: Watt Toolkit（原 Steam++）官网：开源免费的本地网络加速工具，可用于加速 GitHub 访问与下载。
WATT_TOOLKIT_URL = "https://steampp.net/"
#: 「完整角色素材包 / 高清完整角色素材包」的 GitHub 落点；换成独立素材页只改这里。
#: 指向 assets-v1 Release（分件 zip 与 packs-index.json 的实际存放处），
#: 用户点开就能看到 core/extra 分件；仓库根目录仍可从该页一跳到达。
CHARACTER_PACKS_URL = f"{REPO_URL}/releases/tag/assets-v1"

#: 素材包与扩展专用仓库（放素材包/DLC 索引及独立扩展项目，与主仓库解耦；换仓只改这里）。
ANIMATIONS_REPO_URL = "https://github.com/MerZlin/dsh-pet-mod"
ANIMATIONS_RELEASE_TAG = "packs-v1"
#: 应用内下载读的索引。索引作为 Release 资产发布（走 api 直链，永远最新），
#: raw 做兜底；两个都必须是 https 且在 `net/packs.DEFAULT_PACK_HOSTS` 白名单内。
PACK_INDEX_URL = (
    "https://github.com/MerZlin/dsh-pet-mod/releases/download/packs-v1/packs-index.json"
)
#: 索引的兜底源：jsDelivr 有 CDN 缓存可能滞后，raw 只是最后一条路（本机常被 RST）。
PACK_INDEX_FALLBACKS = (
    "https://fastly.jsdelivr.net/gh/MerZlin/dsh-pet-mod@main/packs-index.json",
    "https://raw.githubusercontent.com/MerZlin/dsh-pet-mod/main/packs-index.json",
)

#: 官方统一 DLC 清单（角色素材 / 本地模型 / 功能扩展 / 小游戏与工具 / 内容包）；
#: 主源走 Release 资产（实时最新），兜底依次尝试 jsDelivr、raw 与旧版 packs-index.json。
DLC_INDEX_URL = (
    "https://github.com/MerZlin/dsh-pet-mod/releases/download/packs-v1/dlc-index.json"
)
DLC_INDEX_FALLBACKS = (
    "https://gcore.jsdelivr.net/gh/MerZlin/dsh-pet-mod@main/dlc-index.json",
    "https://fastly.jsdelivr.net/gh/MerZlin/dsh-pet-mod@main/dlc-index.json",
    "https://raw.githubusercontent.com/MerZlin/dsh-pet-mod/main/dlc-index.json",
    PACK_INDEX_URL,
    *PACK_INDEX_FALLBACKS,
)
