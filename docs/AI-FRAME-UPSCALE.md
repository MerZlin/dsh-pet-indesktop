# 离线 2× 素材增强（`tools/upscale_assets.py`）——**已撤出，本文只作历史记录**

> **状态：不采纳 / 已整条撤出（2026-11-18，4.5 完善裁定；Astra2620 范围复审后由主控采纳）。**
> 本文描述的**工具、模块与格式支持都不在产品里**：`tools/upscale_assets.py`、
> `pet/asset_upscale.py`、`tests/test_asset_upscale.py` 已删除，`pet/character_pack.py`
> 不再接受 `upscale-frame-v1` 格式与 `upscale-*` 处理链（素材页也不再显示来源标记）。
> 按裁定"完整撤出、不进 5.0 候选"——**不要照本文去跑命令或按它改代码**。
> 保留本文只为留下当时的判断依据与实现口径（例如为什么 AI 档必须 fail-closed、
> 为什么 alpha 不走模型），历史证据与远端原文仍在原位。
> 现在的准入规则：原生素材包（`format=lossless-frame-v1` + 标准处理链）照旧可用；
> **普通来源元数据不是禁区**——索引里带无害的额外键（含曾经用过的 `provenance` 形状）
> 仍然能读，产品只是不再认识/不再展示它。

**基线**：4.5 收口（2026-11-18，台账 A9 / PR #363 原意）。守护用例曾是 `tests/test_asset_upscale.py`（27 项，随撤出删除）。
**它曾是什么**：一条**离线批处理**入口，把已经解出来的帧（或一段视频、一棵既有素材树）放大 2×，
写成一套**新的、能被产品识别**的角色包。**不是运行时特效**：产品不加载模型、不增线程/定时器，
播放链一个字节都没改。

与 [`ASSET-PIPELINE.md`](ASSET-PIPELINE.md)（webm → 帧序列 → 打包）的关系：本工具是那条链上
「画质」这一个可选台阶，接在**帧序列之后**、打包之前；产出仍是 `anim/<类别>/<名称>/f_*.webp`
同一套目录规则，没有第二个素材根。

## 1. 两档，且必须分得清

| 档位 | 实际做的事 | 产物怎么标 |
|---|---|---|
| `--tier ai` | `onnxruntime` 跑一份**本机现成**的超分 ONNX（x2 或 x4 都行，x4 会缩回 2×）。RGB 走模型，**alpha 走 Lanczos**（绝大多数超分模型不吃 4 通道——如实如此） | `pipeline=upscale-ai-x2`、`meta.encoder="…upscale-x2 ai"`、`provenance.ai=true`、后端写引擎版本 + 模型名 + SHA-256 + 字节数 + 原生倍率 |
| `--tier resample` | 高质量重采样（PIL `LANCZOS`），**不是 AI** | `pipeline=upscale-resample-x2`、`meta.encoder="…upscale-x2 resample"`、`provenance.ai=false`、`backend.engine="lanczos"` |
| `--tier auto` | 有 AI 用 AI；没有就降级，**并在输出里写明原因** | 按实际用的那一档标，`report.fallback_reason` 记原话 |

**AI 档的可用性不猜**：`python tools/upscale_assets.py --probe` 会回答引擎有没有、模型在哪、
原生倍率多少。缺引擎/缺模型/模型坏 → **拒绝且不产出任何文件**（退出码 3），正文写清要装什么、
多大。本仓库**不随包携带超分权重**（第三方权重，体积 20–70 MB 量级，还需要单独的许可登记），
所以"缺模型"是出厂默认状态，不是故障。

## 2. 怎么跑

```bash
# ① 先问一句能不能跑 AI（不碰任何素材）
python tools/upscale_assets.py --probe

# ② 整棵素材树（帧序列世代 = convert_frameseq.py 的产物）
python tools/upscale_assets.py --source assets/characters/shenshen \
    --out ../upscaled --tier ai --model <超分模型.onnx>

# ③ 没有后端时走降级档（产物会自我声明「非 AI」）
python tools/upscale_assets.py --source assets/characters/shenshen \
    --out ../upscaled --tier resample

# ④ 一组帧 / 一段视频（视频交给 imageio-ffmpeg 的 ffmpeg 解帧）
python tools/upscale_assets.py --frames <帧目录> --category idle --out ../upscaled
python tools/upscale_assets.py --video <片段.webm> --category idle --out ../upscaled
```

支持三种输入：`<角色>/frameseq/<类>/<名>.g<戳>/`（逐世代一段，帧率/关键帧间隔读那份 meta）、
`<角色>/<类别>/<片段>/f_*.{png,webp}`（两层素材树）、单段帧目录或视频文件。

**退出码**：`0` 成功（含 `auto` 的如实降级）；`1` 参数/输入错误；`2` 拒绝（要覆盖原件、倍率不是
2×、画布混尺、源为空）；`3` AI 档不可用（缺引擎/缺模型/模型坏，**不留任何文件**）。

## 3. 产物长什么样

```
<out>/<角色>/<版本>-upscale-<W>x<H>/
    character.json          # schema 1 + format=upscale-frame-v1 + pipeline + provenance
    manifest.json           # 源有 body_box 时按 ×2 换算带过来
    anim/<类别>/<名称>/f_0001.webp …（无损 WebP，直通 alpha）
    anim/<类别>/<名称>/meta.json
    upscale-report.json     # 逐段：帧数、进/出尺寸、进/出字节、耗时；总计；自校验布尔值
```

先写 `<…>.tmp` 再原子改名，中途失败不留半套；**输出目录已存在一律拒绝**，源目录内部一律拒绝。

## 4. 「进库」时怎么分得清

`character.json` 的 `provenance` 不是注释，是**准入条件**（`pet/character_pack.py` 解析时强制校验）：
`kind` 必须与处理链一致、`ai` 与 `kind` 不矛盾、`factor` 与 `source.canvas` 乘出来的画布必须等于
索引画布、`source` 里每个来源片段都要有 64 位摘要。缺一维整份索引被拒收；标准档**不许**带这个块。

采纳闸门按**处理链**比对编码档（`character_pack.expected_encoder_for`）：标准两档仍恒等于
`frameseq_provision.ENCODER_DESC`（逐字节不变），增强两档各有一份**刻意不同**的串 —— 所以 AI 产物
不会被当成位精确原素材。界面上「角色与素材 → 已安装的角色包」标题直接写
「高清角色包 · 4.5.0 · AI 2× 增强（非原素材）」或「… · 2× 重采样（非 AI，非原素材）」。

## 5. 明确没做

- **不代下权重、不内置模型**：模型由用户放 `resources/upscale_models/*.onnx`、或用 `--model`
  指名、或设 `DSH_PET_UPSCALE_MODEL`。工具记录实际文件的 SHA-256 与字节数，便于对账。
- **不做 ×4 / ×1.5 输出**：本工具只做 2×；x4 模型会缩小回 2×，`backend.model_factor` 留痕。
- **不改播放架构**：`pet/library.py` 只多一个「按处理链取编码档」的实参，播放/缓存/清扫逻辑不变。
- **没在真机上验过真实超分模型的画质**：本机没有任何超分权重；链路用一张**真的 ONNX 图**
  （`Resize(nearest)`，236 字节，onnxruntime 真执行）证明，画质结论请自行用真实权重复核。
