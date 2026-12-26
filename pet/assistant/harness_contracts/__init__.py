"""随包的 Harness 契约资产（data only）。

`import-bundle.schema.json` 是 Harness 仓库 `contracts/import-bundle.schema.json` 的逐字节
副本，`_provenance.json` 是同一批生成的指纹。两者都由
`scripts/build_harness_bundle.py contracts --write` 复制、由 `contracts --check`（三端构建的
`stage` 里）核对漂移——**不许手改**：改形状只能改 Rust 声明（
`crates/pet-types/src/contracts/import_bundle.rs`）再重新生成。读者只有一个：
`pet/assistant/import_bundle_schema.py`（它按文件路径读，不 import 本包，所以冻结包里这份
目录只要是数据就够）。
"""
