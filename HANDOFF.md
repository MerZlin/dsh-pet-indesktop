# HANDOFF — 当前恢复入口

> 这份文件只回答“现在从哪里继续”。当前状态与证据入口统一维护在 [`docs/CURRENT.md`](docs/CURRENT.md)，不要在这里追加另一份进度记录。

## 开始之前

1. 阅读 [`docs/CURRENT.md`](docs/CURRENT.md)，确认当前代码、Harness、门禁和剩余验收。
2. 阅读 [`AGENTS.md`](AGENTS.md) 的项目约束；需要委派时再看其中的项目编排与模型路由。
3. 检查 `git status`。工作树保留长期累计的未提交改动，不执行 reset、clean、提交、推送或历史清理。
4. 延期项登记在 [`docs/BACKLOG.md`](docs/BACKLOG.md)，开始工作时读取，状态变化时更新。
5. 需要跨上下文恢复具体批次时，按 [`docs/agents/handoff.md`](docs/agents/handoff.md) 在 `.scratch/<feature-slug>/HANDOFF.md` 写活交接；完成后删除或替换，不形成永久过程堆叠。

## 当前继续点

- Python 四分片日志：`.scratch/45-release/full-python-final5-shard-{1,2,3,4}.log`
- 崩溃隔离族：`.scratch/45-release/full-python-final5-isolated.log`，已 3/3 通过
- Stage 引擎：`build/harness-bundle/pet-harness.exe`
- 真实任务编排器：`.scratch/45-release/real-ds-20261220-cycle10/scripts/orchestrate.py`
- PR 草稿：[`docs/PR-DRAFT-4.5.0.md`](docs/PR-DRAFT-4.5.0.md)
- 发布正文：[`docs/RELEASE-v4.5.0.md`](docs/RELEASE-v4.5.0.md)
- GitHub 清理草稿：[`docs/ISSUE-TRIAGE-4.5.md`](docs/ISSUE-TRIAGE-4.5.md)

## 文档边界

- [`docs/INDEX.md`](docs/INDEX.md) 是全部文档的唯一总索引。
- `PR-REPORT-*.md` 和早期设计稿是历史证据，保留原路径，不默认代表当前行为。
- 当前行为以代码与契约为准，其次看 `docs/CURRENT.md` 和最新专题报告。
- 历史测试数字不能替代当前指纹下的结果；真实 GUI 证据使用 Windows QPA，完整 Python 门禁使用 `scripts/ci_shards.py`，不以单进程全量代替。
