# -*- coding: utf-8 -*-
"""产品流程清单守卫：真环境用例的数量与组成不许无声变化。

清单本身在 `tests/product_e2e_manifest.py` 里（自动扫描），基线在
`tests/product_e2e_baseline.json`。这个文件守它三件事：

1. **组成一致**：当前扫描结果与基线逐文件、逐用例相等。差异就是红——想让差异合法，
   必须显式重算基线并 review 那份 diff。这是上游那个"数量守卫"的用例级版本。
2. **判据没被改窄**：`is_real_e2e` 对真面板源码、真 stdio 源码都返回真，对只跑纯逻辑的
   源码返回假。没有这条，把标记常量改成一个不存在的字符串也能让第 1 条继续绿。
3. **清单不是空的**：基线规模低于阈值就是扫描规则坏了，而不是"恰好没有 e2e"。
"""

import json
from pathlib import Path

from tests import product_e2e_manifest as manifest

#: 低于这个规模说明扫描规则坏了，而不是产品恰好没有真环境用例。
#: 阈值定于 2026-11-18：**当天**实测 57 个文件 / 965 个用例，40 / 600 就按那天的规模
#: 留余量定的（约七成 / 约六成）。它们是"扫描规则被改窄"的告警线，不是覆盖率目标，
#: 所以基线长上来也不跟着抬：**现行规模**（2026-11-29 核对 `tests/product_e2e_baseline.json`：
#: 165 个文件 / 2880 个用例；扫描结果与这份基线是否一致由 `test_the_manifest_matches_the_suite` 守）
#: 已是阈值的四倍以上，规则一旦改窄（比如只剩面板那一条）立刻掉到阈值以下。
#: 这两个数字**被用例守着**（`test_the_scale_written_above_matches_the_baseline`）：手抄的
#: 数字必然漂（旧账：这里写过 2869，而基线当时是 2872），所以它不再靠人记得同步。
MINIMUM_FILES = 40
MINIMUM_CASES = 600


def test_the_scale_written_above_matches_the_baseline():
    """阈值理由里那句「现行规模：N 个文件 / M 个用例」不许与基线漂开。

    改基线就同时改这句话，否则红在这一条上 —— 而不是等某天有人发现注释在说谎。
    """
    baseline = manifest.load_baseline()
    files, cases = len(baseline), sum(len(rows) for rows in baseline.values())
    text = Path(__file__).read_text(encoding="utf-8")
    assert f"{files} 个文件 / {cases} 个用例" in text, (
        f"上面的「现行规模」与基线不一致：基线是 {files} 个文件 / {cases} 个用例，"
        "改基线时请同步那一句")


def test_the_manifest_matches_the_suite():
    current = manifest.scan()
    baseline = manifest.load_baseline()

    diff = manifest.differences(current, baseline)
    assert not diff, (
        "产品真环境用例的组成与基线不一致。若这是预期的，跑 "
        "`python -B -m tests.product_e2e_manifest --update` 并逐条 review 那份 diff：\n"
        + "\n".join(diff)
    )


def test_the_detection_rule_still_sees_both_kinds():
    assert manifest.is_real_e2e("panel = AssistantPanel(config, store)\n")
    assert manifest.is_real_e2e("client = HarnessClient(pipe)\n")
    assert manifest.is_real_e2e('bin = os.environ["PET_HARNESS_BIN"]\n')
    assert manifest.is_real_e2e("widget = _panel(tmp_path)\n")
    assert not manifest.is_real_e2e("def test_x():\n    assert 1 == 1\n"), (
        "只跑纯逻辑的用例不该被算成真环境用例——那会让清单冒充覆盖面"
    )


def test_the_baseline_is_not_empty():
    baseline = manifest.load_baseline()
    files = len(baseline)
    cases = sum(len(names) for names in baseline.values())
    assert files >= MINIMUM_FILES, f"只有 {files} 个文件有真环境用例，扫描规则可能被改窄了"
    assert cases >= MINIMUM_CASES, f"只有 {cases} 个真环境用例，扫描规则可能被改窄了"


def test_every_manifest_entry_names_a_real_function():
    """基线与扫描的一致性由第 1 条保证；这条只确认基线里的名字不是手写的幻觉。"""
    baseline = manifest.load_baseline()
    current = manifest.scan()
    for name, cases in baseline.items():
        assert name in current, f"基线里有 {name}，但扫描不到它"
        for case in cases:
            assert case.startswith("test_"), f"{name}::{case} 不像一个用例名"
            assert case in current[name], f"{name}::{case} 在文件里找不到"


def test_the_baseline_file_is_valid_json_with_one_entry_per_file():
    raw = json.loads(manifest.BASELINE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict) and raw, "基线必须是一个非空对象"
    for name, cases in raw.items():
        assert name.endswith(".py"), f"{name} 不是 Python 文件名"
        assert isinstance(cases, list) and cases, f"{name} 没有用例"
        assert len(set(cases)) == len(cases), f"{name} 里有重复用例名"
