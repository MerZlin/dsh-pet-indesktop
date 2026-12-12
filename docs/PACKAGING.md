# 发布二进制契约（`pet-harness` 随产品包分发）

本文只讲**打包**这一面：`pet-harness` 怎么被构建成"可以放进别人机器里的可执行文件"，
以及哪些性质是被门禁钉住的。协议、事件契约与内核语义在 `contracts/`，不在这里。

产品侧的唯一实现是 `D:/dsh-pet-wt-main/scripts/build_harness_bundle.py`（三端构建脚本
都调它）。本仓库不重复一份打包逻辑，只保证下面这些**可被判定的性质**成立。

## 1. 产物形状

| 项 | 值 | 谁钉住 |
| --- | --- | --- |
| crate / bin 名 | `pet-harness` | `crates/pet-harness/Cargo.toml` |
| profile | `release`（`--locked`） | 打包脚本 |
| Windows 目标 | `x86_64-pc-windows-msvc` + `-C target-feature=+crt-static` | 打包脚本的 `RUSTFLAGS` |
| Linux 目标 | 构建机目标（`x86_64-unknown-linux-gnu` 等），不套 `+crt-static`（glibc 静态链接有 NSS/时区坑；基线由产品侧 ELF 地板门守） | 打包脚本 |
| macOS 目标 | 构建机目标（Apple Silicon 上是 `aarch64-apple-darwin`，Intel 上是 `x86_64-apple-darwin`），系统库动态链接 | 打包脚本 |
| 落点（产物内） | `<meipass>/bin/pet-harness[.exe]` | 产品 `pet/harness_client/locate.py` 的 `PACKAGE_BIN_DIR` |

`<meipass>` 是产品侧 PyInstaller 的数据根：Windows/Linux onedir 是 `<name>/_internal`，
macOS `.app` 是 `Contents/Frameworks`。

## 2. 自述（`pet-harness version`）

```
{"name": "pet-harness", "version": "0.1.0", "target": "x86_64-windows"}
```

`doctor` 的 JSON 里同样带 `harnessVersion` 与 `target`。打包脚本要求**清单里的
版本/目标 == 二进制自述的版本/目标**——这条把"拿了一个旧的 `target/release` 去打包"
变成构建期失败，而不是到用户机器上才表现为协议不匹配。

版本号来自 workspace 的 `[workspace.package] version`（`CARGO_PKG_VERSION`），没有第二份。

## 3. 不依赖系统 Rust/Cargo

发布二进制是**静态链接**的 Rust 产物：不需要 rustc、cargo、`rustup`、`libstd` 或任何
Rust DLL。打包脚本用两种方式证明，而不是声明：

1. **静态**：读二进制的导入表（PE `.idata` / ELF `DT_NEEDED` / Mach-O `LC_LOAD_DYLIB`），
   只允许系统库。Windows 上额外**拒绝** `VCRUNTIME140*` / `MSVCP*` / `ucrtbase` /
   `api-ms-win-crt-*`——出现它们说明 `+crt-static` 丢了，而用户机器不一定装了 VC++
   运行库，`_internal/bin` 又不在 DLL 搜索路径里。
2. **动态**：把 PATH 里所有含 `cargo`/`rustc` 的目录剔除、删掉 `CARGO_HOME`/
   `RUSTUP_HOME` 等变量，在这个环境里跑 `version` 与 `doctor --root <隔离目录>`。
   跑不过就中止打包。

Windows 上的实测导入表（`+crt-static`，2026-11-11）：

```
ADVAPI32.dll KERNEL32.dll WS2_32.dll advapi32.dll api-ms-win-core-synch-l1-2-0.dll
bcrypt.dll bcryptprimitives.dll kernel32.dll ntdll.dll ws2_32.dll
```

## 4. 许可与清单

打包时在 `<meipass>/bin/` 里同时落五份文件：

| 文件 | 内容 |
| --- | --- |
| `pet-harness[.exe]` | 二进制本体 |
| `pet-harness.manifest.json` | 版本 / target / sha256 / 大小 / 源码事实（源清单落点与树摘要）/ 导入表 / crate 与许可清单 |
| `pet-harness.source-manifest.json` | **源清单**：逐文件相对路径 + sha256、树摘要 `treeSha256`、树根 `Cargo.lock` 的 sha256、工具链版本 |
| `pet-harness.NOTICE.md` | 第三方声明：参与 release 构建的每个 crate 的版本与许可表达式（build 期辅助 crate 保守计入） |
| `pet-harness.LICENSES.txt` | 第三方许可**全文**（从 crate 源码目录取，去重） |

本仓库自己的 crate 按本仓库 `LICENSE`（MIT）分发；`rusqlite` 的 `bundled` 特性把
SQLite amalgamation 编进二进制，SQLite 属公有领域（https://sqlite.org/copyright.html）。

产物侧还有一个 `pet-harness.verify.json`：打包脚本的校验回执（哈希、自述、导入表、
隔离环境证据、doctor 结果、源清单树摘要）。`pet/harness_client/locate.py` 的
`verify_packaged_binary()` 用它和清单做"实物与清单是否同一份"的比对。

### 4.1 追溯口径：以源清单追溯，不声称 git 提交（2026-11-29）

这棵源码树**没有可用提交**（`git log` 无输出、`git rev-parse HEAD` 解析不出来），
所以清单里既没有 `commit` 字段，也没有「工作树干净」这种断言：`traceability.gitCommit` /
`gitClean` 是显式 `null`。要回答「这个包出自哪份源码」，就拿源码树重算一遍源清单——
`scripts/source_manifest.py verify --manifest <清单> --root <源码树>` 逐条报多/少/改。
清单自称提交或干净会被 `verify` 判为失败（伪称溯源比承认没有基线更坏）。

* 生成/校验的唯一实现是产品仓库的 `scripts/source_manifest.py`，本仓库不重复一份。
* `treeSha256` 的口径：`files` 按 `path` 升序，每项拼 `"<path>\0<sha256>\n"`，UTF-8 取 sha256。
* 排除面是闭集：`target/`、`.git/`、缓存、运行历史（`.sqlite3` / `.lease` / `.log` 等）、
  二进制资产、凭据与用户配置；凭据类文件名在**打开之前**排除，清单里连哈希都不出现。
* 产物侧 `verify` 判三件事：源清单带着、自洽（`treeSha256` ＝ 由 `files` 重算）、
  与 `pet-harness.manifest.json` 的 `source.sourceManifest.treeSha256` 同源。

## 5. 本地怎么跑一遍

```powershell
# 构建 + 门禁 + 写暂存目录（不改产品树）
python D:\dsh-pet-wt-main\scripts\build_harness_bundle.py stage

# 只对一个已有二进制跑门禁（CI/排查用）
python D:\dsh-pet-wt-main\scripts\build_harness_bundle.py gate --binary target\package\release\pet-harness.exe

# 校验某个已经打好的产品包里的那一份
python D:\dsh-pet-wt-main\scripts\build_harness_bundle.py verify --app-dir <onedir 目录>

# 源清单：按源码树重算一遍（多/少/改逐条报出来），这是"这个包出自哪份源码"的唯一判据
python D:\dsh-pet-wt-main\scripts\source_manifest.py verify --manifest <包内>\bin\pet-harness.source-manifest.json --root D:\dsh-pet-4.5\worktrees\harness-4.5
```

打包用的 target 目录是 `target/package/`（`+crt-static` 的 RUSTFLAGS 会让开发机的
增量缓存来回失效，两个目录互不干扰）。

## 6. 未在这里证明的东西

- Linux / macOS 的产物**没有在本机跑过**（本机只有 Windows）。两端脚本的接线、门禁
  代码路径与许可生成是同一份实现，但"跑通"只对 Windows 有证据。
- 签名（Authenticode / codesign）不在这条链上：产品包的签名与公证在发布流程里做，
  改完包内文件后必须重新签名（macOS 的落点步骤刻意排在 `codesign` 之前）。
