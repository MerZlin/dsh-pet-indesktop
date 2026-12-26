from collections import Counter
from types import SimpleNamespace

import pytest

from scripts import ci_shards


@pytest.mark.parametrize("override", [None, "", "./custom target/pet-harness.exe"])
def test_collection_and_shards_inherit_harness_override(monkeypatch, override):
    if override is None:
        monkeypatch.delenv("PET_HARNESS_BIN", raising=False)
    else:
        monkeypatch.setenv("PET_HARNESS_BIN", override)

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

    def resolve(env, *, check_version=False):
        child_overrides.append(env.get("PET_HARNESS_BIN"))
        return "a" * 64, "stable engine"

    monkeypatch.setattr(ci_shards, "_resolve_identity", resolve)
    monkeypatch.setattr(ci_shards.subprocess, "run", collect)
    monkeypatch.setattr(ci_shards.subprocess, "call", run_shard)
    assert ci_shards.main() == 0
    assert child_overrides == [override] * (
        2 + 3 * ci_shards.SHARDS + len(ci_shards.ISOLATED_FAMILIES))


@pytest.mark.parametrize("candidate", ["missing", "not-executable"])
def test_candidate_must_resolve_and_execute_before_pytest(monkeypatch, tmp_path, capsys, candidate):
    binary = tmp_path / "candidate.exe"
    if candidate == "not-executable":
        binary.write_text("not a binary", encoding="utf-8")
        binary.chmod(0o755)
    monkeypatch.setenv("PET_HARNESS_BIN", str(binary))
    collections = []
    monkeypatch.setattr(ci_shards, "_collect_nodes", lambda env: collections.append(env) or [])
    monkeypatch.setattr(ci_shards, "partition", lambda nodes: ([["test_probe.py"]], []))
    monkeypatch.setattr(ci_shards, "_run", lambda paths, env: (0, Counter(skipped=1)))

    assert ci_shards.main(shard_index=1) != 0, "an unavailable engine must not pass the gate"
    assert "没有可用的候选引擎，这次全量门不成立" in capsys.readouterr().out
    assert not collections, "engine preflight must run before pytest collection"


def test_stable_but_different_engine_sha_across_shards_is_red(monkeypatch, capsys):
    first, second = "a" * 64, "b" * 64
    monkeypatch.setattr(ci_shards, "_collect_nodes", lambda env: [])
    monkeypatch.setattr(ci_shards, "partition", lambda nodes: (
        [["first.py"]] * (ci_shards.SHARDS - 1) + [["last.py"]], [],
    ))
    monkeypatch.setattr(ci_shards, "_run", lambda paths, env: (0, Counter(passed=1)))

    samples = iter([first] * (2 * (ci_shards.SHARDS - 1)) + [second, second])

    def resolve(env, *, check_version=False):
        sha = first if check_version else next(samples)
        return sha, f"path=engine sha256={sha} mtime=stable"

    monkeypatch.setattr(ci_shards, "_resolve_identity", resolve)

    assert ci_shards.main() != 0, "per-shard stability is not cross-shard consistency"
    output = capsys.readouterr().out
    assert "跨片引擎 SHA-256 不一致" in output
    for index in range(1, ci_shards.SHARDS + 1):
        sha = second if index == ci_shards.SHARDS else first
        assert f"shard {index}/{ci_shards.SHARDS} SHA-256：before={sha} after={sha}" in output


def test_the_resolved_engine_path_is_pinned_into_every_child(monkeypatch, capsys):
    """预检解析到哪一份，收集/分片/隔离族就查哪一份——传参是同一个绝对路径。"""
    pinned = r"D:\harness\target\release\pet-harness.exe"
    monkeypatch.delenv("PET_HARNESS_BIN", raising=False)
    seen: list[str | None] = []
    monkeypatch.setattr(
        ci_shards, "_resolve_identity",
        lambda env, *, check_version=False: (
            "a" * 64, f"path={pinned} sha256={'a' * 64} mtime=stable"))
    nodes = [f"tests/test_{i}.py::t" for i in range(ci_shards.SHARDS)]
    nodes[2:2] = [f"{path}::t" for family in ci_shards.ISOLATED_FAMILIES for path in family]
    monkeypatch.setattr(ci_shards, "_collect_nodes",
                        lambda env: seen.append(env["PET_HARNESS_BIN"]) or nodes)

    def run(paths, env):
        seen.append(env["PET_HARNESS_BIN"])
        return 0, Counter(passed=1)

    monkeypatch.setattr(ci_shards, "_run", run)
    assert ci_shards.main() == 0
    assert seen and set(seen) == {pinned}, seen
    assert f"[candidate] 子进程 PET_HARNESS_BIN={pinned}" in capsys.readouterr().out
