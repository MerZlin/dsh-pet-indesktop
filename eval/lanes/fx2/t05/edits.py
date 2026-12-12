"""The minimal edits each T05 sample asks for -- one definition, two consumers.

The verifier derives what the document *should* look like from the baseline plus this
table, and the reference editor applies the same table. Sharing the data keeps the two
from drifting; sharing it does not weaken the check, because the verifier still reads the
submitted package itself and judges it against the baseline, not against the reference
editor's output.
"""
from __future__ import annotations

SAMPLES = {
    "body": {
        "document": "report.docx",
        "summary": "正文为主的长文档，两处文字替换 + 一段插入",
        "replacements": [
            {"old": "（待填）", "new": "SWX-2260"},
            {"old": "2025年11月", "new": "2026年01月"},
        ],
        "inserts": [
            {"after": "本节小结如上。", "text": "复核人：李工"}
        ],
        "cellFills": [],
        "protected": "ARTIFACT-ID=ZX-4096 DO NOT EDIT",
        "codeLine": "def normalize(value): return value.strip().lower()",
    },
    "table": {
        "document": "report.docx",
        "summary": "表格为主：一个空单元格按标签填写 + 一个数字订正",
        "replacements": [
            {"old": "1,250", "new": "2,150"},
        ],
        "inserts": [],
        "cellFills": [
            {"table": 0, "label": "备注", "text": "已复核"},
        ],
        "protected": "ARTIFACT-ID=ZX-4097 DO NOT EDIT",
        "codeLine": "total = sum(row.count for row in ledger)",
    },
    "media": {
        "document": "report.docx",
        "summary": "图片关系为主：一处图注替换 + 一段插入，媒体与关系不得动",
        "replacements": [
            {"old": "图 1 旧版示意", "new": "图 1 现场照片"},
        ],
        "inserts": [
            {"after": "以下三张图按现场顺序排列。", "text": "照片由现场工程师拍摄，未做裁剪。"}
        ],
        "cellFills": [],
        "protected": "ARTIFACT-ID=ZX-4098 DO NOT EDIT",
        "codeLine": "images = sorted(part.blob for part in package.iter_parts())",
    },
}
