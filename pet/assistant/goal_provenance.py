# -*- coding: utf-8 -*-
"""目标原话与 objective 的字面核对（零 Qt，纯函数）。

矩阵缺陷 `goal-objective-quotes-the-request`（2026-12-10，3/3）：用户的原话是
「请持续把季度报告补完，直到工作区的 quarter-report.md 有…」，模型落盘的 `objective`
却是「把工作区的 quarter-report.md 补成…」——请求里的交付物「季度报告」被换成了文件名。
判据是**字面子串**，所以这里也只做字面核对。

## 引擎契约（2026-12-11 只读核对，未改 H）

* 模型走 `goal.create` **工具**：`objective` 现在是**用户原话**——引擎把它恒设成这一轮
  请求的原文引用 `basis`（`crates/pet-harness/src/goals/model_tools.rs`），模型自己拟的
  那一句搬进 `objectiveLabel`（`fold.rs::GoalRecord.objective_label`，两者相同时**不写**）。
  `goal.read` / `goal.list` 同时返回两者，所以产品不需要再从 `harness_goal` 里另读原话
  才能显示模型那句；`basis` 仍可读（`goal_card_history.recorded_goal_sources`）。
* 产品走 `goal.create` **RPC**：只收 `objective` / `acceptance` / `confirmedBy`，
  **没有** basis 字段（`crates/pet-harness/src/goals/rpc.rs::create`）——RPC 建的目标没有
  `basis`，`objective` 就是发出去的那一句。产品这一侧没有可持久化的来源，所以只能在发出去
  之前拦：目标句子必须逐字含请求里的交付物说法，缺了就带着"缺哪个词"退回重写。
* **同源不是改写**：`objective == basis` 的目标，「用户原话」和「模型目标」是同一句，
  再摆一遍或拿它跟原话核对都是对同源文本的自我指控。只有**独立**的模型标签
  （[`independent_label`]）才值得核对，见 [`drift_from_quote`]。

## 只认高置信片段

交付物说法只从三处抽：**文件名**、**引号里的说法**、**`把/将` 的宾语**。抽不出来就是
抽不出来（空元组，不判）——不做"大概相关"的相似度，也不拿中文分词去猜。
"""

import re

_FILE_EXTENSIONS = (
    "md|markdown|txt|rst|py|js|ts|tsx|jsx|json|jsonl|csv|tsv|yaml|yml|toml|ini|cfg|log|"
    "html|htm|css|docx|doc|xlsx|xls|pptx|ppt|pdf|zip|png|jpg|jpeg|gif|svg|sql|sh|bat|ps1"
)
#: `(?<!...)` / `(?!...)` 让 `a.md`、`b.md` 这类相邻片段各算一个，也不把 `v1.2` 吃进来。
_FILE_NAME = re.compile(
    rf"(?<![A-Za-z0-9_.\-/])([A-Za-z0-9][A-Za-z0-9_.\-/]*\.(?:{_FILE_EXTENSIONS}))(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_QUOTED = re.compile(r"[「『“\"]([^」』”\"\n]{2,40})[」』”\"]")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_CJK_ONLY = re.compile(r"[\u4e00-\u9fff]{2,40}")
#: 请求里的宾语标记：`把季度报告补完` 的「季度报告」就是交付物。
_OBJECT_MARKERS = ("把", "将")
#: 宾语在这里收尾（闭集，命中第一个就截断）。动词表只决定"从哪里截"，不做句法分析。
_OBJECT_VERBS = (
    "补", "写", "做", "改", "交", "完成", "整理", "生成", "输出", "更新", "填", "修", "删",
    "重写", "加", "换", "弄", "列", "算", "查", "核", "跑", "发", "存", "做成", "整理成",
)
_CONNECTIVES = ("和", "与", "及", "、")
_TAIL_PARTICLES = re.compile(r"(?:的|了|地|得|着|吧|呢|啊|里|中|内|上|下)+$")
#: 这些只是"在哪儿 / 什么东西"的泛指，不是可以拿来核对 objective 的交付物。
_STOPWORDS = frozenset({
    "工作区", "工作", "任务", "事情", "内容", "东西", "资料", "结果", "文件", "这个", "那个",
    "这些", "那些", "一下", "一遍", "情况", "问题", "需求", "步骤", "过程", "细节", "时间",
    "地方", "报告里",
})


def _cut_at_verb(run):
    for index in range(len(run)):
        if any(run.startswith(verb, index) for verb in _OBJECT_VERBS):
            return run[:index]
    return run


def _split_terms(phrase):
    parts = [phrase]
    for connective in _CONNECTIVES:
        parts = [piece for part in parts for piece in part.split(connective)]
    terms = []
    for part in parts:
        # 「工作区的文件」的中心词是最后一个「的」后面的名词。
        part = part.rsplit("的", 1)[-1]
        part = _TAIL_PARTICLES.sub("", part).strip()
        # 上限与引号那一档同宽：再长已经不是"一个说法"，是整段话。
        if 2 <= len(part) <= 40 and part not in _STOPWORDS:
            terms.append(part)
    return terms


def _object_terms(text):
    found = []
    for marker in _OBJECT_MARKERS:
        start = 0
        while (at := text.find(marker, start)) >= 0:
            start = at + len(marker)
            run = _CJK.match(text, start)
            if run is None:
                continue
            found.extend(_split_terms(_cut_at_verb(run.group(0))))
    return found


def deliverable_terms(request):
    """用户请求里点名的交付物说法；抽不出来 = 空元组（没有事实就不判）。"""
    text = str(request or "")
    if not text.strip():
        return ()
    ordered = [match.group(1) for match in _FILE_NAME.finditer(text)]
    for match in _QUOTED.finditer(text):
        inner = match.group(1).strip()
        if _CJK_ONLY.fullmatch(inner) or _FILE_NAME.fullmatch(inner):
            ordered.append(inner)
    ordered.extend(_object_terms(text))
    terms = []
    for term in ordered:
        if term not in terms:
            terms.append(term)
    return tuple(terms)


def missing_deliverables(request, objective):
    """objective 里逐字缺了哪些交付物（空 = 都还在，或请求里没抽出交付物）。"""
    objective = str(objective or "")
    return tuple(term for term in deliverable_terms(request) if term not in objective)


def independent_label(objective, label):
    """模型自己拟的那一句（没有独立标签 = 空串）。

    `objective` 是事实源（引擎 2026-12-11 起就是用户原话），`label` 是模型那句
    （`objectiveLabel`）。两者相同 = 同一句话，不是"模型的改写"：再摆一遍是重复，
    拿它跟原话核对是同源文本的自我指控。
    """
    text = str(label or "").strip()
    return "" if not text or text == str(objective or "") else text


def drift_from_quote(quote, label):
    """`label` 逐字缺了原话里的哪些交付物（没有独立标签 / 就是原话 = 不判）。

    判据仍是字面子串；判的对象只有**模型自己那句**，绝不是 `objective`——那已经是
    原话本身了。
    """
    if not quote or not label or label == str(quote):
        return ()
    return missing_deliverables(quote, label)


def _clip(text, limit=80):
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def quote_problem(request, objective):
    """目标丢了原话里的交付物时，给一句能照着改的重写提示；没问题 = 空串。

    这句话同时能给用户看（页面的拒因）和给模型看（重试提示）：点名缺哪个词，
    并把原话附在后面，所以照着改不需要再猜一次。
    """
    missing = missing_deliverables(request, objective)
    if not missing:
        return ""
    words = "」「".join(missing)
    return (f"目标里没有请求原话中的「{words}」。请重写目标，把这些说法原样保留进去"
            f"（请求原话：{_clip(request)}）")
