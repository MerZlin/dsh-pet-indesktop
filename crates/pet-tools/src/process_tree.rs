//! The process tree of one `exec.run` call.
//!
//! Waiting for the direct child to exit says nothing about what it started: `cmd /c
//! start /b ping` exits in milliseconds and leaves `ping` holding the inherited pipes.
//! Reading that exit as "the tree is still" made the answer claim quiescence while a
//! grandchild was still running, and cost the readers their grace waiting for an end of
//! stream that could not arrive.
//!
//! On Windows the tree is a **Job Object**, assigned at spawn with the child created
//! suspended, so there is no window in which the child (or anything it starts) exists
//! outside the job. Closing the job kills whatever is left in it, and querying it says
//! how many processes are still members — which is the difference between "a kill was
//! requested" and "the tree is empty". The mechanism is the one `dim` ships
//! (`dim-agent-capabilities::host_platform`, MIT, upstream checkout at
//! `D:/dsh-pet-4.5/research/upstream/dim`); the supervision around it is ours.
//!
//! Elsewhere there is no equivalent: a process group would need `libc`, and a kill is
//! still only a kill. That path reports what it cannot prove instead of claiming the
//! same confidence — `confirmed` is `false` and the answer says why.

use std::time::{Duration, Instant};

/// How long a terminated tree gets to report itself empty.
pub(crate) const TREE_CONFIRM: Duration = Duration::from_secs(2);

/// What the container reports about the tree at one instant.
///
/// Both halves come from the same accounting query so "the tree is still active" cannot see a
/// process count from one moment and a CPU total from another.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Default)]
pub(crate) struct TreeActivity {
    /// Processes still in the job; `None` when the platform cannot enumerate.
    pub(crate) active: Option<u32>,
    /// User+kernel CPU time consumed by the job's members; `None` when unavailable. This is
    /// the signal a silent busy process gives and a sleeping one does not.
    pub(crate) cpu_time: Option<Duration>,
}

/// What the answer states about the tree.
pub(crate) struct TreeFacts {
    /// Whether the child was placed in a job object at spawn.
    pub job_assigned: bool,
    /// Whether a kill was asked for — cancellation, deadline, or leftovers after exit.
    pub termination_requested: bool,
    /// How many processes were still in the tree when the direct child was reaped.
    pub leftover_processes: u32,
    /// How many were left after the confirmation window; `None` when the platform cannot
    /// enumerate the tree at all.
    pub active_processes: Option<u32>,
    /// Why the tree could not be enumerated, when it could not.
    pub unavailable: Option<String>,
    /// Whether both stream readers reached end of stream — the other half of "stopped":
    /// a pipe still open means somebody is still holding it.
    pub readers_drained: bool,
}

impl TreeFacts {
    /// Whether the emptiness of the tree was *proven*.
    ///
    /// Only an enumeration can prove it, so the answer is `active_processes == Some(0)`.
    /// **Without a job this is `false`, not `true`**: this platform then knows only that
    /// the direct child was reaped, and a reaped child says nothing about a grandchild
    /// that inherited the pipes — the very failure that made this module exist. Reporting
    /// "confirmed" there is what let a cancelled `exec.run` claim quiescence while a
    /// descendant kept running; the honest answer is `unavailable` plus the reason.
    pub(crate) fn confirmed(&self) -> bool {
        self.active_processes == Some(0)
    }

    pub(crate) fn to_json(&self) -> serde_json::Value {
        serde_json::json!({
            "jobAssigned": self.job_assigned,
            "terminationRequested": self.termination_requested,
            "leftoverProcesses": self.leftover_processes,
            "activeProcesses": self.active_processes,
            "confirmed": self.confirmed(),
            "readersDrained": self.readers_drained,
            "unavailable": self.unavailable,
        })
    }
}

/// What became of the container at spawn time.
pub(crate) enum Attached {
    /// The child is a member of the job: a kill reaches everything it starts, and the job
    /// can say when it is empty.
    InJob,
    /// The container could not be established. The run continues — a machine whose job
    /// assignment fails still has to run commands — with the weaker proof, and the answer
    /// carries the reason.
    WithoutJob(String),
}

/// One tree under supervision.
pub(crate) struct ProcessTree {
    #[cfg(windows)]
    job: Option<windows::Job>,
    #[cfg(not(windows))]
    #[allow(dead_code)]
    nothing: (),
}

impl ProcessTree {
    /// Builds the container the child will be placed in.
    ///
    /// A failure here is not fatal: the run proceeds with the weaker proof it had before
    /// and the answer says the tree could not be enumerated, which is true, instead of
    /// silently reporting the same confidence.
    pub(crate) fn new() -> (ProcessTree, Option<String>) {
        #[cfg(windows)]
        {
            match windows::Job::new() {
                Ok(job) => (ProcessTree { job: Some(job) }, None),
                Err(error) => (
                    ProcessTree { job: None },
                    Some(format!("a job object could not be created: {error}")),
                ),
            }
        }
        #[cfg(not(windows))]
        {
            (
                ProcessTree { nothing: () },
                Some(
                    "this platform has no job object: a descendant that outlives the direct \
                     child cannot be enumerated, so only the direct child's exit is proven"
                        .to_string(),
                ),
            )
        }
    }

    /// The creation flags the spawn has to use for the container to have no escape
    /// window: the child starts suspended and is resumed only once it is a member.
    pub(crate) fn creation_flags() -> u32 {
        #[cfg(windows)]
        {
            windows::CREATE_SUSPENDED | windows::CREATE_NO_WINDOW
        }
        #[cfg(not(windows))]
        {
            0
        }
    }

    pub(crate) fn job_assigned(&self) -> bool {
        #[cfg(windows)]
        {
            self.job.is_some()
        }
        #[cfg(not(windows))]
        {
            false
        }
    }

    /// Puts a freshly spawned (suspended) child into the tree and lets it run.
    ///
    /// The order is the point: assign, then resume. A child that ran before it was a
    /// member could start a process that is not one, and that process is exactly what a
    /// kill has to reach.
    ///
    /// `Err` means the process was **created** (suspended) but the program could not be
    /// resumed, so the user program never started; the caller kills it and must not record
    /// the execution as having run. A *container* that cannot be established is not that:
    /// the run goes ahead with the weaker proof, because a machine whose job assignment is
    /// refused still has to run commands, and the answer says which proof it has.
    pub(crate) fn attach(&mut self, child: &std::process::Child) -> Result<Attached, String> {
        #[cfg(windows)]
        {
            use std::os::windows::io::AsRawHandle;
            let assignment = match &self.job {
                Some(job) => job.assign(child.as_raw_handle() as windows::HANDLE),
                None => Ok(()),
            };
            windows::resume(child.as_raw_handle() as windows::HANDLE, child.id())
                .map_err(|error| format!("the started process could not be resumed: {error}"))?;
            match assignment {
                Ok(()) => Ok(Attached::InJob),
                Err(error) => {
                    // The child is not in the job, so the job can neither reach it nor prove
                    // it gone: dropping it makes the fallback — the tree walk a kill has —
                    // the one consistent path for this run.
                    self.job = None;
                    Ok(Attached::WithoutJob(format!(
                        "the child could not be assigned to a job object ({error}), so its \
                         descendants are reached by a tree walk instead of by the job"
                    )))
                }
            }
        }
        #[cfg(not(windows))]
        {
            let _ = child;
            Ok(Attached::InJob)
        }
    }

    /// Asks for the whole tree to be killed. `false` means the request itself failed.
    pub(crate) fn terminate(&self) -> bool {
        #[cfg(windows)]
        {
            match &self.job {
                Some(job) => job.terminate(1).is_ok(),
                None => false,
            }
        }
        #[cfg(not(windows))]
        {
            false
        }
    }

    /// What the tree is doing right now: how many members it has and how much CPU time all of
    /// them have consumed together.
    pub(crate) fn activity(&self) -> TreeActivity {
        #[cfg(windows)]
        {
            match self.job.as_ref().and_then(|job| job.accounting().ok()) {
                Some(accounting) => TreeActivity {
                    active: Some(accounting.active_processes),
                    cpu_time: Some(accounting.cpu_time),
                },
                None => TreeActivity::default(),
            }
        }
        #[cfg(not(windows))]
        {
            // No portable way to sample a child tree's CPU time without a platform-specific
            // process table (or a pid this container does not hold). Output growth and tree
            // membership stay the only signals here, which is the behaviour this platform had.
            TreeActivity::default()
        }
    }

    /// How many processes are still in the tree, or `None` when it cannot be asked.
    pub(crate) fn active(&self) -> Option<u32> {
        self.activity().active
    }

    /// Waits for the tree to report itself empty, up to [`TREE_CONFIRM`].
    pub(crate) fn wait_empty(&self) -> Option<u32> {
        if !self.job_assigned() {
            return None;
        }
        let deadline = Instant::now() + TREE_CONFIRM;
        loop {
            let active = self.active();
            if active == Some(0) || Instant::now() >= deadline {
                return active;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }
}

impl Drop for ProcessTree {
    fn drop(&mut self) {
        // A job created with `KILL_ON_JOB_CLOSE` kills its members when the handle goes;
        // this makes the moment explicit rather than leaving it to the handle's lifetime.
        #[cfg(windows)]
        if let Some(job) = &self.job {
            let _ = job.terminate(1);
        }
    }
}

#[cfg(windows)]
mod windows {
    use std::io;

    pub(crate) use windows_sys::Win32::Foundation::HANDLE;
    pub(crate) use windows_sys::Win32::System::Threading::{CREATE_NO_WINDOW, CREATE_SUSPENDED};
    use windows_sys::Win32::{
        Foundation::CloseHandle,
        System::{
            Diagnostics::ToolHelp::{
                CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD,
                THREADENTRY32,
            },
            JobObjects::{
                AssignProcessToJobObject, CreateJobObjectW, JobObjectBasicAccountingInformation,
                JobObjectExtendedLimitInformation, QueryInformationJobObject,
                SetInformationJobObject, TerminateJobObject,
                JOBOBJECT_BASIC_ACCOUNTING_INFORMATION, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
                JOB_OBJECT_LIMIT_JOB_MEMORY, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
                JOB_OBJECT_LIMIT_PROCESS_MEMORY, JOB_OBJECT_LIMIT_PROCESS_TIME,
            },
            Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME},
        },
    };

    /// One accounting read of a job: member count plus accumulated CPU time.
    #[derive(Clone, Copy, Debug, PartialEq, Eq)]
    pub(crate) struct JobAccounting {
        pub(crate) active_processes: u32,
        pub(crate) cpu_time: std::time::Duration,
    }

    /// A job whose closing kills whatever is left in it.
    pub(crate) struct Job(HANDLE);

    // The handle is owned by this value and used through `&self` only.
    unsafe impl Send for Job {}
    unsafe impl Sync for Job {}

    impl Job {
        pub(crate) fn new() -> io::Result<Job> {
            Job::with_limits(&crate::process_limits::current())
        }

        /// A job carrying exactly `limits`, whatever the process is configured with.
        ///
        /// This exists so a test can put a real ceiling on a real child without touching the
        /// process-wide configuration — and so the proof that the kernel holds the limits is
        /// one function away from the call that sets them.
        pub(crate) fn with_limits(
            limits: &crate::process_limits::ProcessLimits,
        ) -> io::Result<Job> {
            // SAFETY: an anonymous job with default security; the handle is owned below.
            let handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
            if handle.is_null() {
                return Err(io::Error::last_os_error());
            }
            let job = Job(handle);
            job.set_limits(limits)?;
            Ok(job)
        }

        /// One call, because a job's limits are one structure: setting the kill-on-close
        /// flag separately and then the ceilings would leave a window in which the job has
        /// the first and not the second.
        fn set_limits(&self, limits: &crate::process_limits::ProcessLimits) -> io::Result<()> {
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
            if let Some(bytes) = limits.memory_bytes {
                // Both ceilings, because they answer different questions: the per-process
                // one stops a single runaway, the per-job one stops a thousand small ones.
                // A limit only on the job would let one process take everything; a limit
                // only on the process would let the tree take the machine together.
                info.ProcessMemoryLimit = bytes as usize;
                info.JobMemoryLimit = bytes as usize;
                info.BasicLimitInformation.LimitFlags |=
                    JOB_OBJECT_LIMIT_PROCESS_MEMORY | JOB_OBJECT_LIMIT_JOB_MEMORY;
            }
            if let Some(milliseconds) = limits.cpu_ms {
                // `PerProcessUserTimeLimit` is 100 ns units of **user** time: a program that
                // blocks on IO is not burning CPU, and limiting wall clock is a timeout, not
                // this.
                info.BasicLimitInformation.PerProcessUserTimeLimit = (milliseconds as i64) * 10_000;
                info.BasicLimitInformation.LimitFlags |= JOB_OBJECT_LIMIT_PROCESS_TIME;
            }
            // SAFETY: `info` is passed with the size of its own information class.
            let ok = unsafe {
                SetInformationJobObject(
                    self.0,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const _,
                    std::mem::size_of_val(&info) as u32,
                )
            };
            if ok == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }

        /// The ceilings the kernel actually holds, for a test that has to prove the limits
        /// were set rather than assume it. Gated because nothing in the shipping build
        /// reads it: an accessor nobody calls is dead weight, and a proof that is only
        /// reachable from a test is exactly what this is.
        #[cfg(test)]
        pub(crate) fn limits(&self) -> io::Result<JobLimits> {
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            let mut returned = 0u32;
            // SAFETY: the out-buffer is passed with the size of its own class.
            let ok = unsafe {
                QueryInformationJobObject(
                    self.0,
                    JobObjectExtendedLimitInformation,
                    &mut info as *mut _ as *mut _,
                    std::mem::size_of_val(&info) as u32,
                    &mut returned,
                )
            };
            if ok == 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(JobLimits {
                flags: info.BasicLimitInformation.LimitFlags,
                process_memory: info.ProcessMemoryLimit,
                job_memory: info.JobMemoryLimit,
                per_process_user_time: info.BasicLimitInformation.PerProcessUserTimeLimit,
            })
        }

        pub(crate) fn assign(&self, process: HANDLE) -> io::Result<()> {
            // SAFETY: both handles are live for the duration of the call.
            let ok = unsafe { AssignProcessToJobObject(self.0, process) };
            if ok == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }

        pub(crate) fn terminate(&self, code: u32) -> io::Result<()> {
            // SAFETY: the job handle is owned by `self`.
            if unsafe { TerminateJobObject(self.0, code) } == 0 {
                Err(io::Error::last_os_error())
            } else {
                Ok(())
            }
        }

        pub(crate) fn accounting(&self) -> io::Result<JobAccounting> {
            let mut accounting = JOBOBJECT_BASIC_ACCOUNTING_INFORMATION::default();
            // SAFETY: `accounting` is passed with the size of its own information class.
            let ok = unsafe {
                QueryInformationJobObject(
                    self.0,
                    JobObjectBasicAccountingInformation,
                    &mut accounting as *mut _ as *mut _,
                    std::mem::size_of_val(&accounting) as u32,
                    std::ptr::null_mut(),
                )
            };
            if ok == 0 {
                return Err(io::Error::last_os_error());
            }
            // Both totals cover every process ever assigned to the job, including ones that
            // already exited, so the sum only moves forward — which is what makes it usable as
            // a progress signal. Values are 100 ns ticks.
            let ticks = accounting
                .TotalUserTime
                .max(0)
                .saturating_add(accounting.TotalKernelTime.max(0));
            Ok(JobAccounting {
                active_processes: accounting.ActiveProcesses,
                cpu_time: std::time::Duration::from_nanos((ticks as u64).saturating_mul(100)),
            })
        }
    }

    impl Drop for Job {
        fn drop(&mut self) {
            // SAFETY: the handle is owned and closed exactly once.
            unsafe { CloseHandle(self.0) };
        }
    }

    /// The ceilings a job really carries, as the kernel reports them.
    ///
    /// Public so a test can prove the limits were set on the kernel object instead of
    /// trusting the call that set them: "we asked for a ceiling" and "the job has one" are
    /// two facts.
    #[cfg(test)]
    #[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
    pub(crate) struct JobLimits {
        pub(crate) flags: u32,
        pub(crate) process_memory: usize,
        pub(crate) job_memory: usize,
        pub(crate) per_process_user_time: i64,
    }

    /// Resumes the process that was created suspended.
    ///
    /// `std::process::Child` cannot resume a thread and does not hand out the primary
    /// thread's handle, so the documented route is enumerating the system's threads
    /// (`Thread32First`/`Thread32Next`) until the child's own appears — which on a machine
    /// with several thousand threads costs about half a second *per spawn*, a price no
    /// `exec.run` call can pay. `NtResumeProcess` resumes the process with one call on the
    /// handle we already own. It is not in the SDK's documented surface, but it is present
    /// in every ntdll this product runs on; the enumeration stays as the fallback when it
    /// is not, so a missing export degrades to slow rather than to a child suspended for
    /// ever.
    pub(crate) fn resume(process: HANDLE, pid: u32) -> io::Result<()> {
        if let Some(resumed) = resume_via_ntdll(process) {
            return if resumed {
                Ok(())
            } else {
                Err(io::Error::last_os_error())
            };
        }
        resume_by_enumeration(pid)
    }

    fn resume_via_ntdll(process: HANDLE) -> Option<bool> {
        use windows_sys::Win32::System::LibraryLoader::{GetModuleHandleW, GetProcAddress};
        let ntdll: Vec<u16> = "ntdll.dll\0".encode_utf16().collect();
        // SAFETY: both lookups are plain reads of a module that is already loaded; the
        // resolved symbol is called with one handle argument, which is its signature.
        unsafe {
            let module = GetModuleHandleW(ntdll.as_ptr());
            if module.is_null() {
                return None;
            }
            let symbol = GetProcAddress(module, c"NtResumeProcess".as_ptr().cast())?;
            let resume: unsafe extern "system" fn(HANDLE) -> i32 = std::mem::transmute(symbol);
            Some(resume(process) >= 0)
        }
    }

    /// The fallback: resume every thread that belongs to the child.
    fn resume_by_enumeration(pid: u32) -> io::Result<()> {
        // SAFETY: the snapshot and every thread handle opened here are closed below.
        unsafe {
            let snapshot = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
            if snapshot.is_null() {
                return Err(io::Error::last_os_error());
            }
            let mut entry: THREADENTRY32 = std::mem::zeroed();
            entry.dwSize = std::mem::size_of::<THREADENTRY32>() as u32;
            let mut resumed = false;
            let mut more = Thread32First(snapshot, &mut entry) != 0;
            while more {
                if entry.th32OwnerProcessID == pid {
                    let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                    if !thread.is_null() {
                        resumed |= ResumeThread(thread) != u32::MAX;
                        CloseHandle(thread);
                    }
                    if resumed {
                        break;
                    }
                }
                more = Thread32Next(snapshot, &mut entry) != 0;
            }
            CloseHandle(snapshot);
            if resumed {
                Ok(())
            } else {
                Err(io::Error::other(
                    "no thread of the started process could be resumed",
                ))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn facts(job_assigned: bool, active: Option<u32>) -> TreeFacts {
        TreeFacts {
            job_assigned,
            termination_requested: true,
            leftover_processes: 0,
            active_processes: active,
            unavailable: None,
            readers_drained: true,
        }
    }

    #[test]
    fn an_empty_job_is_the_only_thing_that_counts_as_confirmed() {
        assert!(facts(true, Some(0)).confirmed());
    }

    #[test]
    fn a_job_that_still_holds_a_process_is_not_confirmed() {
        assert!(!facts(true, Some(3)).confirmed());
    }

    /// The failure this pins: a reaped direct child was read as "the tree is still" on a
    /// platform with no job, so a cancelled `exec.run` claimed `CancelledQuiescent` while a
    /// grandchild kept the pipes — and the branch was then let through to the next turn.
    /// No job means nothing was proven, so the answer must not be `true`.
    /// The ceilings are on the **kernel** object, not just in the call that asked for them.
    ///
    /// A job that answers "I was told 128 MiB" while the kernel holds no such limit is the
    /// shape this pins: `QueryInformationJobObject` reads the object back and the flags say
    /// which limits are in force, so a build that sets one and not the other cannot pass.
    #[cfg(windows)]
    #[test]
    fn the_limits_a_job_reports_are_the_ones_it_really_carries() {
        use crate::process_limits::ProcessLimits;
        use windows_sys::Win32::System::JobObjects as limits;
        let born_with = ProcessLimits {
            memory_bytes: Some(128 * 1024 * 1024),
            cpu_ms: Some(30_000),
        };
        let job = windows::Job::with_limits(&born_with).expect("job with limits");
        let reported = job.limits().expect("the kernel reports the limits");
        assert_ne!(
            reported.flags & limits::JOB_OBJECT_LIMIT_PROCESS_MEMORY,
            0,
            "the per-process memory ceiling is in force"
        );
        assert_ne!(
            reported.flags & limits::JOB_OBJECT_LIMIT_JOB_MEMORY,
            0,
            "and the per-job one, or a thousand small children take the machine together"
        );
        assert_ne!(
            reported.flags & limits::JOB_OBJECT_LIMIT_PROCESS_TIME,
            0,
            "the user-CPU ceiling is in force"
        );
        assert_eq!(reported.process_memory, 128 * 1024 * 1024);
        assert_eq!(reported.job_memory, 128 * 1024 * 1024);
        assert_eq!(
            reported.per_process_user_time,
            30_000 * 10_000,
            "Windows counts user time in 100 ns units"
        );

        // And the default is still exactly one flag: a build that never configured a
        // ceiling must not be carrying a number somebody picked for it.
        let bare = windows::Job::with_limits(&ProcessLimits::default()).expect("bare job");
        let reported = bare.limits().expect("the kernel reports the limits");
        assert_eq!(
            reported.flags
                & (limits::JOB_OBJECT_LIMIT_PROCESS_MEMORY
                    | limits::JOB_OBJECT_LIMIT_JOB_MEMORY
                    | limits::JOB_OBJECT_LIMIT_PROCESS_TIME),
            0,
            "no ceiling was asked for, so none is in force"
        );
        assert_ne!(
            reported.flags & limits::JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            0,
            "kill-on-close is not a ceiling: it is always on"
        );
    }

    #[test]
    fn without_a_job_nothing_is_proven() {
        assert!(!facts(false, None).confirmed());
        // Nor does a job-less run become confirmed just because a number came back.
        assert!(!facts(false, Some(2)).confirmed());
    }
}
