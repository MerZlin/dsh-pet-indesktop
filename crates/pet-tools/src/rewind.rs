use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, MismatchClass, PreparedCall, RecheckOutcome, Tool, ToolContext,
    ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::{CancelToken, EffectClass, ErrorClass, RiskLevel};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::path::Path;

pub struct RestoreFile {
    pub before: Option<Vec<u8>>,
    pub after: Option<String>,
}

pub struct RewindRestore(pub BTreeMap<String, RestoreFile>);

impl Tool for RewindRestore {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "rewind.restore".into(), implementation_version: "rewind.restore/1".into(),
            effect_class: EffectClass::Write, risk_level: RiskLevel::Medium,
            read_only: false, concurrent_safe: false, timeout_ms: 30_000,
            max_output_bytes: 4096, approval_requirement: ApprovalRequirement::OnMutation,
            description: "Restore one recorded file version at the user's request; external changes are preserved.".into(),
            parameters: json!({"type":"object","required":["path"],"properties":{"path":{"type":"string"}}}),
        }
    }
    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let path = crate::absolute_argument(arguments, "path", ctx)?;
        crate::ensure_inside_workspace(&path, ctx)?;
        if !self.0.contains_key(&path) {
            return Err(ToolError::invalid_input(
                "path is not in this restore request",
            ));
        }
        crate::build_prepared(
            &self.descriptor(),
            crate::operation_id(ctx)?,
            arguments,
            crate::observe_file(&path),
            None,
        )
    }
    fn recheck(
        &self,
        prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        let target = prepared
            .observation
            .as_ref()
            .ok_or_else(|| ToolError::invalid_input("missing restore target"))?;
        let row = self
            .0
            .get(&target.normalized)
            .ok_or_else(|| ToolError::invalid_input("restore target not bound"))?;
        let now = crate::observe_file(&target.normalized);
        let before = row.before.as_ref().map(|bytes| sha256_digest(bytes));
        let version = if now.version_state == pet_kernel::VersionState::Absent {
            None
        } else {
            now.version.clone()
        };
        if now.version_state == pet_kernel::VersionState::Unknown
            || (version != row.after && version != before)
        {
            return Ok(RecheckOutcome::mismatch(MismatchClass::ContentChanged));
        }
        if now.version_state != target.version_state
            || now.version != target.version
            || now.object_identity != target.object_identity
        {
            return Ok(RecheckOutcome::mismatch(MismatchClass::PathReplaced));
        }
        Ok(RecheckOutcome::proceed())
    }
    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "restore cancelled");
            }
            let Some(target) = prepared.observation.as_ref() else {
                return ToolExecution::not_started(
                    ErrorClass::InvalidInput,
                    "missing restore target",
                );
            };
            if !self
                .recheck(prepared, &ctx)
                .map(|result| result.matched)
                .unwrap_or(false)
            {
                return ToolExecution::not_started(
                    ErrorClass::InvalidInput,
                    "target_changed: external changes kept",
                );
            }
            let row = &self.0[&target.normalized];
            let before = row.before.as_ref().map(|bytes| sha256_digest(bytes));
            if target.version == before
                && (before.is_some() || target.version_state == pet_kernel::VersionState::Absent)
            {
                let mut result = ToolExecution::succeeded("already", b"already".to_vec());
                result.side_effect_started = false;
                return result;
            }
            match commit_bound(
                Path::new(&target.normalized),
                row.before.as_deref(),
                row.after.as_deref(),
            ) {
                Ok(()) => ToolExecution::succeeded("restored", b"restored".to_vec()),
                Err(error) => ToolExecution::not_started(
                    ErrorClass::ExternalError,
                    format!("target_changed: {error}"),
                ),
            }
        })
    }
}

fn commit_bound(path: &Path, bytes: Option<&[u8]>, expected: Option<&str>) -> std::io::Result<()> {
    use std::io::Read;
    let changed = || std::io::Error::other("restore target changed");
    if let Some(expected) = expected {
        let mut options = std::fs::OpenOptions::new();
        options.read(true).write(true);
        #[cfg(windows)]
        {
            use std::os::windows::fs::OpenOptionsExt;
            options.share_mode(0).access_mode(0xC0010000);
        }
        let mut file = options.open(path)?;
        let mut current = Vec::new();
        file.read_to_end(&mut current)?;
        if sha256_digest(&current) != expected {
            return Err(changed());
        }
        if let Some(bytes) = bytes {
            // **先完整暂存，再一次性发布**（绝不能往目标里原地写）。
            //
            // 原地 `write_all → set_len` 一旦被杀就是**半个文件**：用户点了"撤回"，得到的
            // 是一份谁也没写过的内容。这里改成：同目录临时文件写完并 `sync_all`，再核对
            // 目标仍是那一版，最后用一次 rename 把整份内容换上去——被杀的每个时刻，目标
            // 要么是完整的改前版，要么是完整的改后版。
            //
            // 写入前先关掉这把独占句柄：Windows 上还握着 `share_mode(0)` 的句柄时 rename
            // 会失败。关掉之后到 rename 之间有一个很短的窗口（见下），所以发布前**再核一次**。
            drop(file);
            let staged = stage_bytes(path, bytes)?;
            // 发布前最后一次核对：这一步与 rename 之间的窗口是这套写法剩下的全部风险，
            // 而它比"整个写入过程都可能被人改"小一个数量级。
            match std::fs::read(path) {
                Ok(current) => {
                    if sha256_digest(&current) != expected {
                        let _ = std::fs::remove_file(&staged);
                        return Err(changed());
                    }
                }
                Err(error) => {
                    let _ = std::fs::remove_file(&staged);
                    return Err(error);
                }
            }
            publish_staged(&staged, path)
        } else {
            #[cfg(windows)]
            {
                use std::os::windows::io::AsRawHandle;
                #[repr(C)]
                struct Disposition {
                    delete_file: i32,
                }
                #[link(name = "kernel32")]
                unsafe extern "system" {
                    fn SetFileInformationByHandle(
                        handle: *mut std::ffi::c_void,
                        class: i32,
                        data: *const std::ffi::c_void,
                        size: u32,
                    ) -> i32;
                }
                let info = Disposition { delete_file: 1 };
                if unsafe {
                    SetFileInformationByHandle(
                        file.as_raw_handle(),
                        4,
                        &info as *const _ as *const _,
                        std::mem::size_of::<Disposition>() as u32,
                    )
                } == 0
                {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            }
            #[cfg(not(windows))]
            {
                let metadata = file.metadata()?;
                use std::os::unix::fs::MetadataExt;
                let current = std::fs::metadata(path)?;
                if metadata.dev() != current.dev() || metadata.ino() != current.ino() {
                    return Err(changed());
                }
                std::fs::remove_file(path)?;
                Ok(())
            }
        }
    } else if let Some(bytes) = bytes {
        // 目标本来不存在：暂存完整内容，再用"目标必须不存在"的发布原语落地（硬链接不覆盖）。
        let staged = stage_bytes(path, bytes)?;
        let linked = std::fs::hard_link(&staged, path);
        let _ = std::fs::remove_file(&staged);
        linked
    } else {
        Ok(())
    }
}

/// 把 `bytes` 完整写进**目标同目录**的临时文件并落盘（同目录 ⇒ 与目标同一卷，rename 才是替换而非搬运）。
fn stage_bytes(path: &Path, bytes: &[u8]) -> std::io::Result<std::path::PathBuf> {
    use std::io::Write;
    let parent = path
        .parent()
        .ok_or_else(|| std::io::Error::other("restore target has no parent"))?;
    let stem = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("target");
    let stamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|elapsed| elapsed.as_nanos())
        .unwrap_or(0);
    let staged = parent.join(format!(".{stem}.rewind-{}-{stamp}.tmp", std::process::id()));
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&staged)?;
    if let Err(error) = file.write_all(bytes).and_then(|_| file.sync_all()) {
        drop(file);
        let _ = std::fs::remove_file(&staged);
        return Err(error);
    }
    Ok(staged)
}

/// 用一次 rename 把暂存内容换成目标内容（Windows 上是原子替换；POSIX 同理）。
fn publish_staged(staged: &Path, target: &Path) -> std::io::Result<()> {
    match std::fs::rename(staged, target) {
        Ok(()) => Ok(()),
        Err(error) => {
            let _ = std::fs::remove_file(staged);
            Err(error)
        }
    }
}
