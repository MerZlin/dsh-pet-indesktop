# -*- coding: utf-8 -*-
"""迁移束的形状校验：契约是 Harness 生成资产，产品侧只读它（A12 收口）。

背景（真实缺陷，不是假设）：写束的是 `harness_migration.build`，收束的是
`pet-harness import`；后者拿编译进二进制的 `contracts/import-bundle.schema.json` 先校验
`manifest.json`（拒收码 `manifest_schema_invalid`），而 `verify()` 过去只核对字节。
于是 `layout.knownNotMigrated` / `unknownEntries` 被写成对象、契约要字符串数组时：
**逐字节核对全绿、Rust 侧才拒**。本文件钉住四件事：

1. **生成资产就是 Rust 那份**（`pet/assistant/harness_contracts/`）：指纹与资产自洽，
   源码树在时逐字节相同、且与 `contracts/schema-manifest.json` 登记的
   `schemaSha256` 一致；构建辅助脚本的漂移门对"手改过的资产"与"过期的副本"都拒。
2. **打包接线**：三端都 `--add-data` 到 `pet/assistant/harness_contracts`，且**只**挂在
   chat 变体分支上（读者在 `pet.assistant` 里，no-chat 变体整包排掉它）。
3. **verdict 与导入方一致**：Rust 契约自带的 12 份夹具（`accept-*` / `reject-*`）
   在 Python 侧得到同一个结论——这是"产品侧换库实现"最容易走样的地方，用导入方的
   夹具当判据，比抄字段表可靠。
4. **fail-closed**：契约缺失 / 读不懂 / 出现本模块没实现的关键字，一律 `ok=False`；
   形状不对的束必须带上 `manifest_schema_invalid:<pointer>:<关键字>`，不许静默通过。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from pet.assistant import harness_migration as mig
from pet.assistant import import_bundle_schema as schema_mod

from tests.test_harness_migration import _assistant_root, _cfg, _save_session
from tests.test_module_manifest import handwritten_add_data, load_packaging_datas

ROOT = Path(__file__).resolve().parents[1]
BUILD_HELPER = ROOT / "scripts" / "build_harness_bundle.py"
#: 三端 ``--add-data`` 的唯一实现（本文件只判「这份资产在不在派生结果里」）。
PACKAGING_DATAS = ROOT / "scripts" / "packaging_datas.py"
BUILD_SCRIPTS = {
    "windows": ROOT / "scripts" / "build_onedir.ps1",
    "linux": ROOT / "scripts" / "build_linux.sh",
    "macos": ROOT / "scripts" / "build_macos.sh",
}
#: 三端构建脚本里这条 `--add-data` 的行内标记（token 相同，分隔符不同）。
SHIPPED_DIR = "assistant/harness_contracts"


def load_build_helper():
    """把构建辅助脚本当模块加载（它自己 import 产品的契约落点与 locate 接口）。"""
    spec = importlib.util.spec_from_file_location("build_harness_bundle", BUILD_HELPER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


helper = load_build_helper()


def rust_harness_root():
    """harness 源码工作树（`--harness-root` / `PET_HARNESS_SOURCE` / 祖先搜索，单一实现）。"""
    try:
        return helper.resolve_harness_root(None)
    except helper.GateFailure as error:
        pytest.skip(f"本机没有 harness 源码树：{error}")


# ---------------------------------------------------------------- 束夹具
def _source_tree(tmp_path, *, name="assistant"):
    """造一份带 layout 条目的旧数据根：一个会话 + 一个未迁移目录 + 一个陌生文件。"""
    cfg = _cfg(tmp_path)
    root = _assistant_root(cfg)
    _save_session(cfg, messages=[("user", "把日期改一下"), ("assistant", "改好了")])
    (root / "drafts").mkdir(parents=True, exist_ok=True)
    (root / "stray.txt").write_text("陌生内容", encoding="utf-8")
    return cfg, root


def _built_bundle(tmp_path):
    """真实产出的束（manifest 最后落盘），返回束目录。"""
    _, root = _source_tree(tmp_path)
    out = tmp_path / "bundle"
    mig.build(root, out)
    return out


def _rewrite_manifest(bundle: Path, mutate) -> None:
    """改 `.manifest.json` 后原样写回（**不动** records/blobs：要证明红的是形状，不是字节）。"""
    path = bundle / mig.MANIFEST_NAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    mutate(manifest)
    path.write_text(
        json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8")


def _blob_files(bundle: Path) -> list:
    return sorted((bundle / mig.BLOBS_DIR_NAME / mig.BLOB_ALGO_DIR).iterdir())


# ================================================ 一、生成资产（Rust 那份的唯一副本）
class TestGeneratedContractAsset:
    def test_the_asset_and_its_provenance_are_one_generation(self):
        """资产存在、指纹自洽、指纹指向 Rust 声明与生成器（不是手写的第二份形状）。"""
        asset = schema_mod.SCHEMA_PATH
        assert asset.is_file(), f"生成资产不在：{asset}"
        data = asset.read_bytes()
        provenance = json.loads(schema_mod.PROVENANCE_PATH.read_text(encoding="utf-8"))
        assert provenance["contractId"] == schema_mod.CONTRACT_ID
        assert provenance["sha256"] == hashlib.sha256(data).hexdigest()
        assert provenance["sha256"] == provenance["schemaSha256"]
        assert provenance["sourceFile"] == "crates/pet-types/src/contracts/import_bundle.rs"
        assert "xtask" in str(provenance["generator"])
        assert json.loads(data.decode("utf-8"))["$id"].endswith(
            "/" + schema_mod.SCHEMA_NAME)

    def test_the_build_helper_accepts_the_checked_in_asset(self):
        """`stage` 每次跑的那道门对当前资产是绿的，且如实标注漂移是否核实过。"""
        facts = helper.contract_asset_facts(None)
        assert facts["contractId"] == schema_mod.CONTRACT_ID
        assert facts["drift"] == "unverified", "没有源码树时不许声称逐字节比过"

    def test_the_asset_is_byte_identical_to_the_rust_contract(self):
        """源码树在时逐字节比对，且与 `schema-manifest.json` 登记的 sha 一致。"""
        facts = helper.contract_asset_facts(rust_harness_root())
        assert facts["drift"] == "identical", facts

    def test_a_hand_edited_asset_is_refused(self, tmp_path, monkeypatch):
        """改形状只能改 Rust 声明：资产被就地改过 → 指纹门当场红。"""
        tampered = tmp_path / schema_mod.SCHEMA_NAME
        tampered.write_bytes(schema_mod.SCHEMA_PATH.read_bytes().replace(
            b'"additionalProperties": false', b'"additionalProperties": true', 1))
        monkeypatch.setattr(helper, "CONTRACT_SCHEMA", tampered)
        with pytest.raises(helper.GateFailure) as error:
            helper.contract_asset_facts(None)
        assert "指纹" in str(error.value)

    def test_a_stale_copy_is_refused_instead_of_shipped(self, tmp_path, monkeypatch):
        """Rust 契约变了、产品副本没跟上 → 构建失败（否则两侧各自"自洽"却对不上）。"""
        provenance = json.loads(schema_mod.PROVENANCE_PATH.read_text(encoding="utf-8"))
        fresh = schema_mod.SCHEMA_PATH.read_bytes().replace(
            b"G3-1 legacy migration bundle manifest", b"G3-1 legacy migration bundle manifest v2", 1)
        fake_root = _fake_rust_tree(tmp_path, source_bytes=fresh,
                                    canonical=provenance["canonicalSha256"])
        with pytest.raises(helper.GateFailure) as error:
            helper.contract_asset_facts(fake_root)
        assert "不一致" in str(error.value)

    def test_a_source_that_disagrees_with_the_generated_manifest_is_refused(
            self, tmp_path, monkeypatch):
        """Rust 生成物与 `schema-manifest.json` 登记不同步（xtask generate 没跑完）→ 拒。"""
        fake_root = _fake_rust_tree(tmp_path, source_bytes=schema_mod.SCHEMA_PATH.read_bytes(),
                                    manifest_sha="0" * 64)
        with pytest.raises(helper.GateFailure) as error:
            helper.contract_asset_facts(fake_root)
        assert "登记" in str(error.value)


def _fake_rust_tree(tmp_path, *, source_bytes: bytes, manifest_sha: str | None = None,
                    canonical: str = "c" * 64) -> Path:
    """一份最小的 harness 仓库形状（只够契约门用：contracts/ 两份文件）。"""
    root = tmp_path / "harness-4.5"
    contracts = root / "contracts"
    contracts.mkdir(parents=True)
    (contracts / schema_mod.SCHEMA_NAME).write_bytes(source_bytes)
    entry = {
        "id": schema_mod.CONTRACT_ID,
        "schemaFile": schema_mod.SCHEMA_NAME,
        "sourceFile": "crates/pet-types/src/contracts/import_bundle.rs",
        "schemaSha256": manifest_sha or hashlib.sha256(source_bytes).hexdigest(),
        "canonicalSha256": canonical,
    }
    (contracts / "schema-manifest.json").write_text(
        json.dumps({"contracts": [entry]}), encoding="utf-8")
    return root


# ================================================ 二、打包接线（chat 变体 / no-chat 边界）
class TestPackagingWiring:
    def test_the_asset_is_shipped_by_all_three_build_scripts(self):
        """chat 变体带上 ``pet/assistant/harness_contracts``：漏了只会静默退化成"只核对字节"。

        三端这一行不再手写：条目由 ``scripts/packaging_datas.py`` 从模块目录派生
        （``pet/assistant/`` 里除 ``.py`` 之外的一切），三端取同一份输出。
        """
        assert schema_mod.SCHEMA_PATH.parent == ROOT / "pet" / "assistant" / "harness_contracts"
        datas = load_packaging_datas()
        shipped = {entry.source for entry in datas.entries_for("webm-chat")}
        assert f"pet/{SHIPPED_DIR}" in shipped, "派生的数据清单里没有这份契约资产"
        # 三端平台布局都一样（分隔符/路径风格不同，条目相同）
        for platform in datas.SEPARATORS:
            pairs = datas.add_data_args("webm-chat", platform)[1::2]
            assert any(SHIPPED_DIR.replace("/", "\\" if platform == "windows" else "/")
                       in pair for pair in pairs), platform
        # 脚本里不许再手写这一条（手写 = 第二份真相，漏改不报错）
        for name, script in BUILD_SCRIPTS.items():
            handwritten = handwritten_add_data(script, "harness_contracts")
            assert not handwritten, (
                f"{name} 里又出现了手写的契约资产 --add-data（{handwritten}）——"
                "只能从 scripts/packaging_datas.py 取")

    def test_the_asset_only_reaches_chat_variants(self):
        """读者在 `pet.assistant` 里：no-chat 变体整包排掉它，资产也不许跟着进产物。"""
        datas = load_packaging_datas()
        chat = {entry.source for entry in datas.entries_for("webm-chat")}
        assert any(SHIPPED_DIR in source for source in chat), "chat 变体应当带上它"
        for variant in ("webm", "gif"):
            sources = {entry.source for entry in datas.entries_for(variant)}
            leaked = sorted(source for source in sources if SHIPPED_DIR in source)
            assert not leaked, (
                f"{variant} 会带上契约资产 {leaked}——读者所在的 pet.assistant 在这个"
                "变体里被整包排掉了")


# ================================================ 三、与导入方同一个结论（Rust 夹具当判据）
def test_the_verdict_agrees_with_the_rust_fixtures():
    """导入方自带的 12 份夹具在 Python 侧得到同一个结论（accept / reject 逐份对账）。

    判据取自导入方，不是本模块自说自话：夹具里既有"今天迁移器写出来的那份 manifest"
    （`accept-full-bundle`），也有 unknown 成员、写坏的 digest、`readOnly: false` 这些
    必须被拒的形状。
    """
    fixtures = rust_harness_root() / "contracts" / "fixtures" / "import-bundle"
    cases = sorted(fixtures.glob("*.json"))
    assert len(cases) >= 10, f"契约夹具太少（{len(cases)}）"
    for path in cases:
        case = json.loads(path.read_text(encoding="utf-8"))
        problems = schema_mod.problems(case["manifest"])
        if case["schema"] == "accept":
            assert problems == (), f"{path.name}: 契约要求接受，实际拒了 {problems}"
        else:
            assert problems, f"{path.name}: 契约要求拒收，实际通过了"


# ================================================ 四、行为：合法束与五类坏束
class TestVerifyBehaviour:
    def test_a_real_bundle_matches_the_contract(self, tmp_path):
        """今天迁移器写出来的束直接通过形状校验（生产者与契约没走样）。"""
        bundle = _built_bundle(tmp_path)
        manifest = mig.read_manifest(bundle)
        assert schema_mod.problems(manifest) == ()
        verification = mig.verify(bundle)
        assert verification.ok is True, verification.problems

    def test_a_layout_written_as_objects_is_refused_before_the_importer(self, tmp_path):
        """缺陷本体：`layout` 的成员写成对象（契约要字符串数组）必须在 Python 侧红。"""
        bundle = _built_bundle(tmp_path)
        _rewrite_manifest(bundle, lambda manifest: manifest["layout"].__setitem__(
            "knownNotMigrated", [{"path": "drafts", "reason": "draft_of_unsent_input"}]))
        verification = mig.verify(bundle)
        assert verification.ok is False
        assert verification.problems == (
            "manifest_schema_invalid:/layout/knownNotMigrated/0:type",), verification.problems
        # 同一个束的字节面仍然是好的：这正是旧实现"全绿"的原因，形状必须自己挡住。
        assert not [item for item in verification.problems
                    if item.startswith(("records_", "blob_", "bundle_id"))]

    def test_an_unknown_manifest_member_is_refused(self, tmp_path):
        """多一个成员就是"写给别的迁移器"的束：拒收，不许静默丢弃。"""
        bundle = _built_bundle(tmp_path)
        _rewrite_manifest(bundle, lambda manifest: manifest.__setitem__("futureMember", 1))
        verification = mig.verify(bundle)
        assert verification.ok is False
        assert verification.problems == (
            "manifest_schema_invalid:/futureMember:additionalProperties",), verification.problems

    def test_a_source_that_claims_it_was_written_is_refused(self, tmp_path):
        """`source.readOnly` 是 `const true`：整条回滚说法都靠它。"""
        bundle = _built_bundle(tmp_path)
        _rewrite_manifest(bundle, lambda manifest: manifest["source"].__setitem__(
            "readOnly", False))
        verification = mig.verify(bundle)
        assert verification.ok is False
        assert verification.problems == (
            "manifest_schema_invalid:/source/readOnly:const",), verification.problems

    def test_a_missing_blob_is_still_reported(self, tmp_path):
        """形状通过之后字节面照旧逐项核对（形状门不是替代品）。"""
        bundle = _built_bundle(tmp_path)
        victim = _blob_files(bundle)[0]
        victim.unlink()
        verification = mig.verify(bundle)
        assert verification.ok is False
        assert any(item.startswith("blob_missing:") for item in verification.problems), \
            verification.problems
        assert not [item for item in verification.problems
                    if item.startswith(schema_mod.PROBLEM_PREFIX)]

    def test_a_missing_contract_fails_closed(self, tmp_path):
        """没有契约就**不放行**：宁可挡住导入，也不拿"读不懂"当合规。"""
        bundle = _built_bundle(tmp_path)
        verification = mig.verify(bundle, schema_path=tmp_path / "no-such.schema.json")
        assert verification.ok is False
        assert verification.problems[0].startswith("schema_missing:"), verification.problems

    def test_a_malformed_contract_fails_closed_instead_of_raising(self, tmp_path):
        """契约自己被写坏（`required` 不是数组、`minLength` 是字符串）→ 出问题串，不抛异常。"""
        bundle = _built_bundle(tmp_path)
        malformed = tmp_path / "malformed.schema.json"
        malformed.write_text(json.dumps({
            "type": "object",
            "required": "format",
            "properties": {"label": {"type": "string", "minLength": "long"}},
        }), encoding="utf-8")
        verification = mig.verify(bundle, schema_path=malformed)
        assert verification.ok is False
        assert any(item.endswith(":schema_node") for item in verification.problems), \
            verification.problems

    def test_a_contract_using_an_unimplemented_keyword_fails_closed(self, tmp_path):
        """契约出现本模块没实现的关键字（`enum`）→ 失败，而不是"看不懂就放行"。"""
        bundle = _built_bundle(tmp_path)
        stricter = tmp_path / "enum.schema.json"
        stricter.write_text(json.dumps({"type": "object", "enum": [{}]}), encoding="utf-8")
        verification = mig.verify(bundle, schema_path=stricter)
        assert verification.ok is False
        assert verification.problems == ("schema_keyword_unsupported:enum",), verification.problems

        broken = tmp_path / "broken.schema.json"
        broken.write_text("{not json", encoding="utf-8")
        unreadable = mig.verify(bundle, schema_path=broken)
        assert unreadable.ok is False
        assert unreadable.problems[0].startswith("schema_unparsable:")
