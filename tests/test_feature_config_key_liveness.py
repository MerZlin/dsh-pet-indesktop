# -*- coding: utf-8 -*-
"""``config_keys`` 的活键判据：登记成模块配置面的键必须真的有消费者。

背景（审计 F14）：``festival_reminder_animation`` / ``festival_birthday`` 是
「有控件、零读点」的死开关，撤掉可见承诺后键与默认值仍要保留（不丢旧用户的值），
但它们被登记成了 ``config_keys``——于是「模块的配置面」这句话里混进了两个谁都
不读的键。读者（和模块级重置、设置页投影）看到一个登记在册的键，合理假定它有
消费者，这个假定不成立就是主动误导。

本文件钉的是分桶：

- ``config_keys`` 只放**有消费者**的键；
- ``legacy_config_keys`` 放零读点的**配置兼容键**（保留数据，不冒充配置面）；
- 一个键只属于一个桶。

判据（为什么是「配置层之外出现一次」而不是「有 ``get(...)``」）：这个仓库里大量
配置键是**通过变量或声明式字段表**读的——``_get(config, "assistant_harness_args")``
的第一实参是 config，TTS 后端把键名当 ``TtsField`` 的字段登记进表里再统一取，
快捷键表把键名当 ``action → key`` 映射的值。要求「字面量直接坐在 ``get`` 的括号里」
会把这些真读点全判死（实测 141 个键里冤红 18 个）。所以判据退到一条更笨但不会
冤的线上：**这个键必须在 ``pet/config.py`` 之外出现过**——config.py 是配置层本身，
出厂默认表与 ``reload()`` 读回白名单只做记账（把值搬进内存），不是消费者。反过来
也成立：只在记账表里出现的键就是零读点键，正是本文件要拦的那一类。

这条判据**不**证明消费者是活的（死开关另走 ``AGENTS.md`` §15 的消融审计），它只
证明「这个键不是纯记账」。判据的代价写在明处：将来若某个键只在 config.py 的归一化
里出现（有清洗没有消费者），本文件会判死它——那正是该被人工复核的形态，处理办法
要么接一个真消费者，要么承认它是兼容键、收进 ``legacy_config_keys``。
"""
from __future__ import annotations

import ast
import functools
import tomllib
from pathlib import Path

import pytest

from pet.config import Config
from pet.features import DECLARED_FEATURES, FEATURES, STATIC_FEATURES

ROOT = Path(__file__).resolve().parents[1]
PET = ROOT / "pet"

#: 配置层本身：出厂默认表 + ``reload()`` 读回白名单 + 归一化。它出现的键只证明
#: 「这个键会被搬进内存」，不证明有人消费。
CONFIG_LAYER = PET / "config.py"

#: 声明层自身：它们**写**模块清单，不能同时充当「有消费者」的证据（否则在
#: features.py 里抄一遍就自己证明自己）。
DECLARATION_FILES = frozenset({"pet/features.py", "pet/module_manifest.py"})


@functools.lru_cache(maxsize=4)
def _string_literals_outside_config_layer() -> frozenset[str]:
    """``pet/`` 里 ``config.py`` 与声明层之外的字符串字面量（AST 取，注释不算）。"""
    literals: set[str] = set()
    for path in sorted(PET.rglob("*.py")):
        relative = path.relative_to(ROOT).as_posix()
        if "__pycache__" in path.parts or relative in DECLARATION_FILES:
            continue
        if path == CONFIG_LAYER:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                literals.add(node.value)
    return frozenset(literals)


def _has_consumer(key: str, literals: frozenset[str]) -> bool:
    """点号键按根段 + 叶段判（``chat.providers.<id>.vision_model`` 在代码里分段访问）。"""
    if "." not in key:
        return key in literals
    segments = key.split(".")
    return segments[0] in literals and segments[-1] in literals


def _raw_manifest(feature_id: str) -> dict:
    return tomllib.loads((PET / feature_id / "module.toml").read_text(encoding="utf-8"))


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_a_key_lives_in_exactly_one_bucket(feature_id):
    """活键桶与兼容键桶互斥：同一个键进两处，读的人就不知道哪边是真的。"""
    spec = FEATURES[feature_id]
    overlap = set(spec.config_keys) & set(spec.legacy_config_keys)
    assert overlap == set(), f"{feature_id}: {sorted(overlap)} 同时在 config_keys 与 legacy_config_keys"


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_config_keys_are_not_pure_bookkeeping(feature_id):
    """``config_keys`` 里的每个键都得在配置层之外露过面（见模块头：判据与代价）。"""
    literals = _string_literals_outside_config_layer()
    missing = [key for key in FEATURES[feature_id].config_keys if not _has_consumer(key, literals)]
    assert missing == [], (
        f"{feature_id}: 这些键只在配置层记账表里出现，没有任何消费者——"
        f"接一个真消费者，或者承认它是兼容键、收进 legacy_config_keys：{missing}"
    )


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_legacy_keys_are_exempt_from_the_consumer_rule_but_keep_their_defaults(feature_id):
    """兼容键不受消费者约束（零读点正是它们的定义），但默认值必须还在。

    键与默认值一起保留才叫「不丢旧用户的值」：只有键没有默认值，``reload()`` 会把
    旧配置里那个键当未知键丢掉，用户盘上的历史值下一次保存就没了。
    """
    spec = FEATURES[feature_id]
    defaults = Config._initial_data()
    for key in spec.legacy_config_keys:
        assert key in defaults, (
            f"{feature_id}: 兼容键 {key} 没有出厂默认值——旧配置里的历史值会在下一次 reload 里丢失"
        )


@pytest.mark.parametrize("feature_id", sorted(FEATURES))
def test_declaration_and_static_layer_agree_on_both_buckets(feature_id):
    """``module.toml`` 与静态清单两个桶都要一致（过渡期两层并存，不一致就是悬案）。"""
    declared = DECLARED_FEATURES[feature_id]
    static = STATIC_FEATURES[feature_id]
    raw = _raw_manifest(feature_id)["module"]
    assert declared.config_keys == static.config_keys == tuple(raw.get("config_keys", ())), feature_id
    assert declared.legacy_config_keys == static.legacy_config_keys == tuple(
        raw.get("legacy_config_keys", ())
    ), feature_id


def test_the_two_known_dead_switches_are_registered_as_legacy():
    """本文件存在的理由：两个已知死开关必须待在兼容键桶里，不许溜回 config_keys。"""
    spec = FEATURES["festival"]
    dead = {"festival_reminder_animation", "festival_birthday"}
    assert dead <= set(spec.legacy_config_keys)
    assert dead & set(spec.config_keys) == set()
