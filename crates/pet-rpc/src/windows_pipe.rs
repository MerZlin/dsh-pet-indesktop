//! The Windows named-pipe endpoint: one name, one owner, many client instances.
//!
//! Two properties matter and they are not the same thing:
//!
//! * **unique creation** — the first instance is created with
//!   `FILE_FLAG_FIRST_PIPE_INSTANCE`, so a second *server* for the same profile
//!   cannot create the name (Windows fails that create with `ERROR_ACCESS_DENIED`)
//!   and cannot join the endpoint either;
//! * **many clients** — the same server keeps creating further instances of the
//!   same pipe name, one per client. `nMaxInstances` bounds how many may exist at
//!   once; the connection quota itself is still enforced by the server with
//!   `-32022`.
//!
//! The DACL is deny-by-default and names only `SYSTEM` and the current user's SID.
//! It is built from SDDL, applied at creation (no post-creation race), and read
//! back before the endpoint is considered ready, so a descriptor with
//! `WD`/`AU`/`BU`/`IU`/`AN` can never be served by silence.
//!
//! No credential is read: the only identity material touched is the process
//! token's user SID, which is an access-control identifier, not a secret.

use std::ffi::c_void;
use std::io;
use std::os::windows::io::RawHandle;
use std::ptr;

use tokio::net::windows::named_pipe::NamedPipeServer;
use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, LocalFree, ERROR_ACCESS_DENIED, ERROR_NO_DATA, ERROR_PIPE_BUSY,
    ERROR_PIPE_CONNECTED, ERROR_SEM_TIMEOUT, HANDLE, INVALID_HANDLE_VALUE,
};
use windows_sys::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, SDDL_REVISION_1,
};
use windows_sys::Win32::Security::{
    GetSecurityDescriptorDacl, GetTokenInformation, TokenUser, ACCESS_ALLOWED_ACE, ACE_HEADER,
    SE_DACL_PROTECTED, TOKEN_QUERY, TOKEN_USER,
};
use windows_sys::Win32::Storage::FileSystem::{
    FILE_FLAG_FIRST_PIPE_INSTANCE, FILE_FLAG_OVERLAPPED, PIPE_ACCESS_DUPLEX,
};
use windows_sys::Win32::System::Pipes::{
    CreateNamedPipeW, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_WAIT,
};
use windows_sys::Win32::System::SystemServices::ACCESS_ALLOWED_ACE_TYPE;
use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};

/// `SYSTEM`.
pub const SYSTEM_SID: &str = "S-1-5-18";
/// `WD`, `AU`, `BU`, `IU`, `AN` — every alias the contract forbids on this endpoint.
pub const FORBIDDEN_SIDS: [(&str, &str); 5] = [
    ("WD", "S-1-1-0"),
    ("AU", "S-1-5-11"),
    ("BU", "S-1-5-32-545"),
    ("IU", "S-1-5-4"),
    ("AN", "S-1-5-7"),
];

const BUFFER_BYTES: u32 = 64 * 1024;

fn wide(text: &str) -> Vec<u16> {
    let mut buffer: Vec<u16> = text.encode_utf16().collect();
    buffer.push(0);
    buffer
}

fn last_error() -> io::Error {
    io::Error::from_raw_os_error(unsafe { GetLastError() } as i32)
}

fn read_wide(pointer: *const u16) -> String {
    let mut length = 0usize;
    unsafe {
        while *pointer.add(length) != 0 {
            length += 1;
        }
        String::from_utf16_lossy(std::slice::from_raw_parts(pointer, length))
    }
}

/// The current process's user SID as text (`S-1-5-21-…`).
pub fn current_user_sid() -> io::Result<String> {
    unsafe {
        let mut token: HANDLE = ptr::null_mut();
        if OpenProcessToken(GetCurrentProcess(), TOKEN_QUERY, &mut token) == 0 {
            return Err(last_error());
        }
        let sid_text = (|| {
            let mut needed = 0u32;
            // First call sizes the buffer; it is expected to fail that way.
            GetTokenInformation(token, TokenUser, ptr::null_mut(), 0, &mut needed);
            if needed == 0 {
                return Err(last_error());
            }
            let mut buffer = vec![0u8; needed as usize];
            if GetTokenInformation(
                token,
                TokenUser,
                buffer.as_mut_ptr().cast(),
                needed,
                &mut needed,
            ) == 0
            {
                return Err(last_error());
            }
            let user = &*(buffer.as_ptr() as *const TOKEN_USER);
            let mut text: *mut u16 = ptr::null_mut();
            if ConvertSidToStringSidW(user.User.Sid, &mut text) == 0 {
                return Err(last_error());
            }
            let text_value = read_wide(text);
            LocalFree(text as *mut c_void);
            Ok(text_value)
        })();
        CloseHandle(token);
        sid_text
    }
}

/// A security descriptor built from the endpoint SDDL, freed on drop.
pub struct PipeAcl {
    descriptor: *mut c_void,
    sddl: String,
}

impl PipeAcl {
    /// `D:P` — a protected DACL, so no inherited ACE can widen it afterwards.
    pub fn for_current_user() -> io::Result<PipeAcl> {
        let user = current_user_sid()?;
        if user.is_empty() || user == SYSTEM_SID {
            // Running as SYSTEM would make "SYSTEM + the current user" a single
            // ACE; refuse to guess what the operator meant.
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "the current process runs as SYSTEM; the endpoint DACL would collapse",
            ));
        }
        if let Some((alias, _)) = FORBIDDEN_SIDS
            .iter()
            .find(|(_, sid)| sid.eq_ignore_ascii_case(&user))
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("the current process runs as {alias}; that is not a per-user endpoint"),
            ));
        }
        let sddl = format!("D:P(A;;GA;;;SY)(A;;GA;;;{user})");
        PipeAcl::from_sddl(&sddl)
    }

    pub fn from_sddl(sddl: &str) -> io::Result<PipeAcl> {
        let text = wide(sddl);
        let mut descriptor: *mut c_void = ptr::null_mut();
        let ok = unsafe {
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                text.as_ptr(),
                SDDL_REVISION_1,
                &mut descriptor,
                ptr::null_mut(),
            )
        };
        if ok == 0 || descriptor.is_null() {
            return Err(last_error());
        }
        Ok(PipeAcl {
            descriptor,
            sddl: sddl.to_string(),
        })
    }

    pub fn sddl(&self) -> &str {
        &self.sddl
    }

    /// Reads the descriptor back: which SIDs does it actually grant, and is the
    /// DACL protected? This is what the endpoint refuses to serve without.
    pub fn report(&self) -> io::Result<AclReport> {
        let mut present = 0;
        let mut acl: *mut windows_sys::Win32::Security::ACL = ptr::null_mut();
        let mut defaulted = 0;
        let ok = unsafe {
            GetSecurityDescriptorDacl(self.descriptor, &mut present, &mut acl, &mut defaulted)
        };
        if ok == 0 {
            return Err(last_error());
        }
        if present == 0 || acl.is_null() {
            return Ok(AclReport {
                sddl: self.sddl.clone(),
                protected: self.protected(),
                ace_count: 0,
                sids: Vec::new(),
                forbidden: Vec::new(),
            });
        }
        let mut sids = Vec::new();
        let ace_count = unsafe { (*acl).AceCount as u32 };
        let mut cursor = unsafe { (acl as *const u8).add(std::mem::size_of_val(&*acl)) };
        for _ in 0..ace_count {
            let header = unsafe { &*(cursor as *const ACE_HEADER) };
            let size = header.AceSize as usize;
            if size < std::mem::size_of::<ACE_HEADER>() {
                break;
            }
            if header.AceType == ACCESS_ALLOWED_ACE_TYPE as u8 {
                let ace = unsafe { &*(cursor as *const ACCESS_ALLOWED_ACE) };
                let sid = &ace.SidStart as *const u32 as *const c_void;
                let mut text: *mut u16 = ptr::null_mut();
                if unsafe { ConvertSidToStringSidW(sid as *mut c_void, &mut text) } != 0 {
                    sids.push(read_wide(text));
                    unsafe { LocalFree(text as *mut c_void) };
                }
            }
            cursor = unsafe { cursor.add(size) };
        }
        let forbidden: Vec<String> = sids
            .iter()
            .filter(|sid| {
                FORBIDDEN_SIDS
                    .iter()
                    .any(|(_, forbidden_sid)| sid.as_str() == *forbidden_sid)
            })
            .cloned()
            .collect();
        Ok(AclReport {
            sddl: self.sddl.clone(),
            protected: self.protected(),
            ace_count,
            sids,
            forbidden,
        })
    }

    fn protected(&self) -> bool {
        let control = unsafe {
            (*(self.descriptor as *const windows_sys::Win32::Security::SECURITY_DESCRIPTOR)).Control
        };
        control & SE_DACL_PROTECTED != 0
    }

    fn attributes(&self) -> windows_sys::Win32::Security::SECURITY_ATTRIBUTES {
        windows_sys::Win32::Security::SECURITY_ATTRIBUTES {
            nLength: std::mem::size_of::<windows_sys::Win32::Security::SECURITY_ATTRIBUTES>()
                as u32,
            lpSecurityDescriptor: self.descriptor,
            bInheritHandle: 0,
        }
    }
}

impl Drop for PipeAcl {
    fn drop(&mut self) {
        if !self.descriptor.is_null() {
            unsafe {
                LocalFree(self.descriptor);
            }
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AclReport {
    pub sddl: String,
    /// The DACL is protected (`P`), so nothing can be inherited into it.
    pub protected: bool,
    pub ace_count: u32,
    pub sids: Vec<String>,
    /// Any SID matching `WD`/`AU`/`BU`/`IU`/`AN`.
    pub forbidden: Vec<String>,
}

impl AclReport {
    /// The endpoint is only usable when it grants exactly `SYSTEM` and the user,
    /// protects the DACL, and grants nobody else.
    pub fn is_narrowed_to(&self, user_sid: &str) -> bool {
        self.protected
            && self.forbidden.is_empty()
            && self.ace_count == 2
            && self.sids.len() == 2
            && self.sids.iter().any(|sid| sid == SYSTEM_SID)
            && self.sids.iter().any(|sid| sid == user_sid)
    }
}

/// Creates one pipe instance (pending until a client connects).
///
/// `first` must be true only for the very first instance of the endpoint: that is
/// what makes creation unique. Later instances join the same name for additional
/// clients and must not carry the flag (Windows would refuse).
pub fn create_instance(
    pipe_name: &str,
    first: bool,
    max_instances: u32,
    acl: &PipeAcl,
) -> io::Result<NamedPipeServer> {
    let name = wide(pipe_name);
    let mut open_mode = PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED;
    if first {
        open_mode |= FILE_FLAG_FIRST_PIPE_INSTANCE;
    }
    let pipe_mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS;
    let attributes = acl.attributes();
    let handle = unsafe {
        CreateNamedPipeW(
            name.as_ptr(),
            open_mode,
            pipe_mode,
            max_instances,
            BUFFER_BYTES,
            BUFFER_BYTES,
            0,
            &attributes,
        )
    };
    if handle == INVALID_HANDLE_VALUE {
        return Err(last_error());
    }
    match unsafe { NamedPipeServer::from_raw_handle(handle as RawHandle) } {
        Ok(server) => Ok(server),
        Err(error) => {
            unsafe {
                CloseHandle(handle);
            }
            Err(error)
        }
    }
}

/// True for the connect failures that mean "that client left before we accepted it"
/// rather than "the endpoint is broken".
pub fn is_transient_connect_error(error: &io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(code)
            if code == ERROR_NO_DATA as i32
                || code == ERROR_PIPE_CONNECTED as i32
                || code == ERROR_SEM_TIMEOUT as i32
    )
}

pub fn is_name_taken(error: &io::Error) -> bool {
    error.raw_os_error() == Some(ERROR_ACCESS_DENIED as i32)
}

pub fn is_at_capacity(error: &io::Error) -> bool {
    error.raw_os_error() == Some(ERROR_PIPE_BUSY as i32)
}
