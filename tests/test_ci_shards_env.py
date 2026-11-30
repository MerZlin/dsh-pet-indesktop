from types import SimpleNamespace

import pytest

from scripts import ci_shards


@pytest.mark.parametrize("override", [None, "", "./custom target/pet-harness.exe"])
def test_collection_and_shards_inherit_harness_override(monkeypatch, tmp_path, override):
    if override is None:
        monkeypatch.delenv("PET_HARNESS_BIN", raising=False)
    else:
        monkeypatch.setenv("PET_HARNESS_BIN", override)

    monkeypatch.setattr(ci_shards, "__file__", str(tmp_path / "product/scripts/ci_shards.py"))
    legacy_binary = (tmp_path / "dsh-pet-4.5/evidence/45/ds-harness-fix-target"
                     / "debug/pet-harness.exe")
    legacy_binary.parent.mkdir(parents=True)
    legacy_binary.touch()

    child_overrides = []

    # 收集清单里必须出现隔离族文件：`ci_shards.partition` 会核对"隔离族真的被收集到"，
    # 拼错/改名当场报错，而不是静默少跑一族。位置也照真实收集序放在块中间——隔离族
    # 摘出去之后分片仍有文件，不会被误当成"这一片不跑了"。
    collected = [f"tests/test_{i}.py" for i in range(ci_shards.SHARDS)]
    isolated = [path for family in ci_shards.ISOLATED_FAMILIES for path in family]
    collected[2:2] = isolated

    def collect(_args, *, env, **_kwargs):
        child_overrides.append(env.get("PET_HARNESS_BIN"))
        return SimpleNamespace(returncode=0, stdout="".join(
            f"{path}::test_case\n" for path in collected))

    def run_shard(_args, *, env):
        child_overrides.append(env.get("PET_HARNESS_BIN"))
        return 0

    monkeypatch.setattr(ci_shards.subprocess, "run", collect)
    monkeypatch.setattr(ci_shards.subprocess, "call", run_shard)
    assert ci_shards.main() == 0
    assert child_overrides == [override] * (
        1 + ci_shards.SHARDS + len(ci_shards.ISOLATED_FAMILIES))
