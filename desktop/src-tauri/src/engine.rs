use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};
use std::ffi::OsString;
use std::fs::{File, TryLockError};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{
    Arc, Condvar, Mutex, MutexGuard, TryLockError as MutexTryLockError,
    atomic::{AtomicBool, AtomicU64, Ordering},
    mpsc::{self, RecvTimeoutError},
};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};
use tauri::{AppHandle, Manager};
use tauri_plugin_shell::ShellExt;

#[path = "engine/inbox_conversations.rs"]
mod inbox_conversations;
pub use inbox_conversations::{InboxConversationPage, InboxConversationQuery};

#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
#[cfg(windows)]
use windows_sys::Win32::{
    Foundation::INVALID_HANDLE_VALUE,
    System::{
        Diagnostics::ToolHelp::{
            CreateToolhelp32Snapshot, TH32CS_SNAPTHREAD, THREADENTRY32, Thread32First, Thread32Next,
        },
        JobObjects::{
            AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
            JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation,
            SetInformationJobObject, TerminateJobObject,
        },
        Threading::{
            CREATE_NO_WINDOW, CREATE_SUSPENDED, OpenThread, ResumeThread, THREAD_SUSPEND_RESUME,
        },
    },
};

const PROTOCOL_VERSION: u8 = 1;
const CONFIG_INITIALIZATION_REQUEST_TIMEOUT: Duration = Duration::from_secs(10);
const DISCLOSURE_REQUEST_TIMEOUT: Duration = Duration::from_secs(5);
const ENGINE_LOCK_RETRY: Duration = Duration::from_millis(5);
const ENGINE_PIPE_POLL: Duration = Duration::from_millis(10);
const MAX_ENGINE_STDOUT_BYTES: usize = 16 * 1024 * 1024;
const MAX_ENGINE_STDERR_BYTES: usize = 64 * 1024;

#[derive(Clone)]
pub(crate) struct AdmissionLease(Arc<()>);

impl AdmissionLease {
    pub(crate) fn new() -> Self {
        Self(Arc::new(()))
    }

    fn is_same(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }
}

pub(crate) trait CancellationParticipant: Send + Sync {
    fn cancel_and_wait(&self);
}

#[derive(Default)]
struct CancellationRegistry {
    next_id: AtomicU64,
    participants: Mutex<BTreeMap<u64, Arc<dyn CancellationParticipant>>>,
    empty: Condvar,
}

#[derive(Default)]
struct CancellationState {
    cancelled: AtomicBool,
    registry: CancellationRegistry,
}

#[derive(Clone, Default)]
pub(crate) struct CancellationToken {
    state: Arc<CancellationState>,
}

pub(crate) struct CancellationRegistration {
    state: Arc<CancellationState>,
    id: Option<u64>,
}

impl Drop for CancellationRegistration {
    fn drop(&mut self) {
        let Some(id) = self.id.take() else {
            return;
        };
        let mut participants = self
            .state
            .registry
            .participants
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        participants.remove(&id);
        if participants.is_empty() {
            self.state.registry.empty.notify_all();
        }
    }
}

impl CancellationToken {
    pub(crate) fn new() -> Self {
        Self::default()
    }

    pub(crate) fn cancel(&self) {
        self.state.cancelled.store(true, Ordering::SeqCst);
        let participants: Vec<_> = self
            .state
            .registry
            .participants
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner)
            .values()
            .cloned()
            .collect();
        for participant in participants {
            participant.cancel_and_wait();
        }
    }

    pub(crate) fn is_cancelled(&self) -> bool {
        self.state.cancelled.load(Ordering::SeqCst)
    }

    pub(crate) fn register(
        &self,
        participant: Arc<dyn CancellationParticipant>,
    ) -> CancellationRegistration {
        let id = self.state.registry.next_id.fetch_add(1, Ordering::SeqCst);
        let mut participants = self
            .state
            .registry
            .participants
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let cancelled = self.is_cancelled();
        let id = if cancelled {
            None
        } else {
            participants.insert(id, Arc::clone(&participant));
            Some(id)
        };
        drop(participants);
        if cancelled {
            participant.cancel_and_wait();
        }
        CancellationRegistration {
            state: Arc::clone(&self.state),
            id,
        }
    }

    pub(crate) fn wait_for_registrations(&self) {
        let mut participants = self
            .state
            .registry
            .participants
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        while !participants.is_empty() {
            participants = self
                .state
                .registry
                .empty
                .wait(participants)
                .unwrap_or_else(std::sync::PoisonError::into_inner);
        }
    }
}

fn cancellation_requested(cancellations: &[CancellationToken]) -> bool {
    cancellations.iter().any(CancellationToken::is_cancelled)
}

fn engine_cancelled() -> EngineError {
    EngineError::host(
        "engine_cancelled",
        "Watcher engine operation was cancelled during shutdown",
    )
}

fn default_config_path(home_dir: &Path) -> PathBuf {
    home_dir.join(".config/eom-email-watcher/config.toml")
}

#[derive(Debug)]
struct HostOperationLock {
    file: File,
}

impl HostOperationLock {
    fn acquire(path: &Path) -> Result<Self, EngineError> {
        let mut options = File::options();
        options.read(true).write(true).create(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        #[cfg(windows)]
        // Match Python filelock's read/write sharing while denying deletion so
        // every contender continues to coordinate through the same pathname.
        std::os::windows::fs::OpenOptionsExt::share_mode(&mut options, 0x0000_0003);
        let file = options.open(path).map_err(|_| {
            EngineError::host(
                "operation_lock_unavailable",
                "Desktop operation locking is unavailable",
            )
        })?;
        match file.try_lock() {
            Ok(()) => Ok(Self { file }),
            Err(TryLockError::WouldBlock) => Err(EngineError::host(
                "operation_busy",
                "Another watcher operation is already running",
            )),
            Err(TryLockError::Error(_)) => Err(EngineError::host(
                "operation_lock_unavailable",
                "Desktop operation locking is unavailable",
            )),
        }
    }
}

impl Drop for HostOperationLock {
    fn drop(&mut self) {
        if let Err(error) = self.file.unlock() {
            eprintln!("desktop operation lock could not be released: {error}");
        }
    }
}

#[cfg(windows)]
struct WindowsJob {
    handle: OwnedHandle,
}

#[cfg(windows)]
impl WindowsJob {
    fn new() -> io::Result<Self> {
        // SAFETY: null security attributes and name request a private job with
        // default security. The returned owned handle is closed on every path.
        let raw_handle = unsafe { CreateJobObjectW(std::ptr::null(), std::ptr::null()) };
        if raw_handle.is_null() {
            return Err(io::Error::last_os_error());
        }

        // SAFETY: CreateJobObjectW returned a non-null, newly owned handle.
        let handle = unsafe { OwnedHandle::from_raw_handle(raw_handle) };
        let job = Self { handle };
        job.set_kill_on_close(true)?;
        Ok(job)
    }

    fn set_kill_on_close(&self, enabled: bool) -> io::Result<()> {
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        if enabled {
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        }
        let limits_size = u32::try_from(std::mem::size_of_val(&limits))
            .expect("Windows job limit structure size fits in u32");
        // SAFETY: the handle is a live job object and `limits` remains valid for
        // the duration of this synchronous call.
        if unsafe {
            SetInformationJobObject(
                self.handle.as_raw_handle(),
                JobObjectExtendedLimitInformation,
                std::ptr::from_ref(&limits).cast(),
                limits_size,
            )
        } == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn assign(&self, child: &Child) -> io::Result<()> {
        // SAFETY: both handles remain live for the duration of this call. A
        // successful assignment causes future descendants to inherit the job.
        if unsafe { AssignProcessToJobObject(self.handle.as_raw_handle(), child.as_raw_handle()) }
            == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn terminate(&self) {
        // SAFETY: the owned handle remains live. Closing it later is a second
        // fail-safe because the job was configured with KILL_ON_JOB_CLOSE.
        let _ = unsafe { TerminateJobObject(self.handle.as_raw_handle(), 1) };
    }

    fn release_descendants(&self) -> io::Result<()> {
        // The request completed normally. Clear KILL_ON_JOB_CLOSE before the
        // last job handle closes so user-facing descendants such as the OAuth
        // browser remain open.
        self.set_kill_on_close(false)
    }
}

#[cfg(windows)]
fn resume_suspended_process(process_id: u32) -> io::Result<()> {
    // SAFETY: this creates an owned system snapshot handle; the process id is
    // the child returned by Command::spawn and is used only for matching.
    let raw_snapshot = unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0) };
    if raw_snapshot == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: CreateToolhelp32Snapshot returned a valid, newly owned handle.
    let snapshot = unsafe { OwnedHandle::from_raw_handle(raw_snapshot) };
    let mut entry = THREADENTRY32 {
        dwSize: u32::try_from(std::mem::size_of::<THREADENTRY32>())
            .expect("Windows thread entry size fits in u32"),
        ..THREADENTRY32::default()
    };
    // SAFETY: `entry` has the required size and remains live for enumeration.
    if unsafe { Thread32First(snapshot.as_raw_handle(), &mut entry) } == 0 {
        return Err(io::Error::last_os_error());
    }

    loop {
        if entry.th32OwnerProcessID == process_id {
            // SAFETY: the enumerated thread belongs to our suspended child and
            // the returned owned handle is closed on every path.
            let raw_thread = unsafe { OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID) };
            if raw_thread.is_null() {
                return Err(io::Error::last_os_error());
            }
            // SAFETY: OpenThread returned a non-null, newly owned handle.
            let thread = unsafe { OwnedHandle::from_raw_handle(raw_thread) };
            // SAFETY: this is the primary thread of the child created with
            // CREATE_SUSPENDED; u32::MAX is the documented failure sentinel.
            if unsafe { ResumeThread(thread.as_raw_handle()) } == u32::MAX {
                return Err(io::Error::last_os_error());
            }
            return Ok(());
        }
        // SAFETY: `entry` and the snapshot remain valid for enumeration.
        if unsafe { Thread32Next(snapshot.as_raw_handle(), &mut entry) } == 0 {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                "suspended engine primary thread was unavailable",
            ));
        }
    }
}

struct EngineChildProcess {
    process: Child,
    #[cfg(windows)]
    job: WindowsJob,
}

impl EngineChildProcess {
    fn spawn(command: &mut Command) -> io::Result<Self> {
        #[cfg(windows)]
        let job = WindowsJob::new()?;
        #[cfg(windows)]
        // CREATE_SUSPENDED closes the spawn-before-assignment race: the engine
        // cannot create descendants until it belongs to the terminating job.
        // CREATE_NO_WINDOW preserves the sidecar's piped JSON protocol without
        // flashing a console window.
        command.creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED);
        let process = command.spawn()?;
        #[cfg(windows)]
        let process = match job.assign(&process) {
            Ok(()) => process,
            Err(error) => {
                let mut process = process;
                job.terminate();
                let _ = process.kill();
                let _ = process.wait();
                return Err(error);
            }
        };
        Ok(Self {
            process,
            #[cfg(windows)]
            job,
        })
    }

    fn terminate(&mut self) {
        #[cfg(unix)]
        if let Ok(group_id) = i32::try_from(self.process.id()) {
            // The child starts a dedicated process group, so this also terminates
            // uv-launched Python descendants that would otherwise retain locks.
            // SAFETY: the negative id targets only the process group created for
            // this child; it is not derived from frontend or engine input.
            unsafe {
                libc::kill(-group_id, libc::SIGKILL);
            }
        }
        #[cfg(windows)]
        self.job.terminate();
        let _ = self.process.kill();
        let _ = self.process.wait();
    }

    #[cfg(windows)]
    fn resume(&mut self) -> io::Result<()> {
        if self.process.try_wait()?.is_none() {
            resume_suspended_process(self.process.id())?;
        }
        Ok(())
    }
}

struct EngineChildControl {
    process: Mutex<Option<EngineChildProcess>>,
}

impl EngineChildControl {
    fn with_process<T>(
        &self,
        operation: impl FnOnce(&mut EngineChildProcess) -> io::Result<T>,
    ) -> io::Result<T> {
        let mut process = self
            .process
            .lock()
            .map_err(|_| io::Error::other("Engine child process is unavailable"))?;
        let process = process
            .as_mut()
            .ok_or_else(|| io::Error::other("Engine child process is unavailable"))?;
        operation(process)
    }

    fn terminate(&self) {
        if let Ok(mut process) = self.process.lock()
            && let Some(process) = process.as_mut()
        {
            process.terminate();
        }
    }

    fn complete(&self, success: bool) -> io::Result<()> {
        let mut slot = self
            .process
            .lock()
            .map_err(|_| io::Error::other("Engine child process is unavailable"))?;
        let process = slot
            .take()
            .ok_or_else(|| io::Error::other("Engine child process is unavailable"))?;
        #[cfg(windows)]
        if success {
            process.job.release_descendants()?;
        } else {
            process.job.terminate();
        }
        #[cfg(not(windows))]
        let _ = success;
        drop(process);
        Ok(())
    }
}

impl CancellationParticipant for EngineChildControl {
    fn cancel_and_wait(&self) {
        self.terminate();
    }
}

struct EngineChild {
    control: Arc<EngineChildControl>,
    stdout: Option<EnginePipeDrain>,
    stderr: Option<EnginePipeDrain>,
    _registrations: Vec<CancellationRegistration>,
}

struct DrainedPipe {
    bytes: Vec<u8>,
    overflowed: bool,
}

struct EnginePipeDrain {
    result: mpsc::Receiver<io::Result<DrainedPipe>>,
    worker: Option<JoinHandle<()>>,
}

#[derive(Clone, Copy)]
enum EngineOutputAbort {
    Cancelled,
    TimedOut,
}

enum EngineOutputError {
    Io,
    Cancelled,
    TimedOut,
    StdoutTooLarge,
    StderrTooLarge,
}

struct EngineOutput {
    status: ExitStatus,
    stdout: Vec<u8>,
    stderr: Vec<u8>,
}

impl EnginePipeDrain {
    fn spawn(
        name: &'static str,
        reader: impl Read + Send + 'static,
        limit: usize,
    ) -> io::Result<Self> {
        let (sender, result) = mpsc::sync_channel(1);
        let worker = std::thread::Builder::new()
            .name(name.into())
            .spawn(move || {
                let _ = sender.send(drain_engine_pipe(reader, limit));
            })?;
        Ok(Self {
            result,
            worker: Some(worker),
        })
    }

    fn receive(
        &mut self,
        control: &EngineChildControl,
        cancellations: &[CancellationToken],
        deadline: Option<Instant>,
        abort: &mut Option<EngineOutputAbort>,
    ) -> io::Result<DrainedPipe> {
        let result = loop {
            if abort.is_none() && cancellation_requested(cancellations) {
                *abort = Some(EngineOutputAbort::Cancelled);
                control.terminate();
            }
            if abort.is_none() && deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                *abort = Some(EngineOutputAbort::TimedOut);
                control.terminate();
            }

            let wait = deadline
                .map(|deadline| deadline.saturating_duration_since(Instant::now()))
                .filter(|remaining| !remaining.is_zero())
                .unwrap_or(ENGINE_PIPE_POLL)
                .min(ENGINE_PIPE_POLL);
            match self.result.recv_timeout(wait) {
                Ok(result) => break result,
                Err(RecvTimeoutError::Timeout) => continue,
                Err(RecvTimeoutError::Disconnected) => {
                    break Err(io::Error::other("Engine pipe drain stopped unexpectedly"));
                }
            }
        };
        self.join()?;
        result
    }

    fn join(&mut self) -> io::Result<()> {
        let Some(worker) = self.worker.take() else {
            return Ok(());
        };
        worker
            .join()
            .map_err(|_| io::Error::other("Engine pipe drain panicked"))
    }
}

fn drain_engine_pipe(mut reader: impl Read, limit: usize) -> io::Result<DrainedPipe> {
    let mut bytes = Vec::with_capacity(limit.min(8 * 1024));
    let mut overflowed = false;
    let mut buffer = [0_u8; 8 * 1024];
    loop {
        let count = reader.read(&mut buffer)?;
        if count == 0 {
            break;
        }
        let remaining = limit.saturating_sub(bytes.len());
        let retained = remaining.min(count);
        bytes.extend_from_slice(&buffer[..retained]);
        overflowed |= retained < count;
    }
    Ok(DrainedPipe { bytes, overflowed })
}

impl EngineChild {
    fn spawn(command: &mut Command, cancellations: &[CancellationToken]) -> io::Result<Self> {
        let process = EngineChildProcess::spawn(command)?;
        let control = Arc::new(EngineChildControl {
            process: Mutex::new(Some(process)),
        });
        let registrations = cancellations
            .iter()
            .map(|cancellation| {
                cancellation.register(Arc::clone(&control) as Arc<dyn CancellationParticipant>)
            })
            .collect();
        #[cfg(windows)]
        if let Err(error) = control.with_process(EngineChildProcess::resume) {
            control.terminate();
            return Err(error);
        }
        let (stdout, stderr) = match control.with_process(|process| {
            let stdout = process
                .process
                .stdout
                .take()
                .ok_or_else(|| io::Error::other("Engine stdout was unavailable"))?;
            let stderr = process
                .process
                .stderr
                .take()
                .ok_or_else(|| io::Error::other("Engine stderr was unavailable"))?;
            Ok((stdout, stderr))
        }) {
            Ok(pipes) => pipes,
            Err(error) => {
                control.terminate();
                return Err(error);
            }
        };
        let mut stdout = match EnginePipeDrain::spawn(
            "email-watcher-engine-stdout",
            stdout,
            MAX_ENGINE_STDOUT_BYTES,
        ) {
            Ok(stdout) => stdout,
            Err(error) => {
                control.terminate();
                return Err(error);
            }
        };
        let stderr = match EnginePipeDrain::spawn(
            "email-watcher-engine-stderr",
            stderr,
            MAX_ENGINE_STDERR_BYTES,
        ) {
            Ok(stderr) => stderr,
            Err(error) => {
                control.terminate();
                let _ = stdout.join();
                return Err(error);
            }
        };
        Ok(Self {
            control,
            stdout: Some(stdout),
            stderr: Some(stderr),
            _registrations: registrations,
        })
    }

    fn take_stdin(&self) -> io::Result<Option<std::process::ChildStdin>> {
        self.control
            .with_process(|process| Ok(process.process.stdin.take()))
    }

    fn try_wait(&self) -> io::Result<Option<std::process::ExitStatus>> {
        self.control
            .with_process(|process| process.process.try_wait())
    }

    fn terminate(&self) {
        self.control.terminate();
    }

    fn collect_output(
        mut self,
        status: ExitStatus,
        cancellations: &[CancellationToken],
        deadline: Option<Instant>,
    ) -> Result<EngineOutput, EngineOutputError> {
        let mut abort = None;
        let stdout = self
            .stdout
            .as_mut()
            .ok_or(EngineOutputError::Io)?
            .receive(&self.control, cancellations, deadline, &mut abort)
            .map_err(|_| EngineOutputError::Io)?;
        let stderr = self
            .stderr
            .as_mut()
            .ok_or(EngineOutputError::Io)?
            .receive(&self.control, cancellations, deadline, &mut abort)
            .map_err(|_| EngineOutputError::Io)?;
        self.stdout = None;
        self.stderr = None;

        if abort.is_none() && cancellation_requested(cancellations) {
            abort = Some(EngineOutputAbort::Cancelled);
            self.control.terminate();
        }
        if abort.is_none() && deadline.is_some_and(|deadline| Instant::now() >= deadline) {
            abort = Some(EngineOutputAbort::TimedOut);
            self.control.terminate();
        }
        match abort {
            Some(EngineOutputAbort::Cancelled) => return Err(EngineOutputError::Cancelled),
            Some(EngineOutputAbort::TimedOut) => return Err(EngineOutputError::TimedOut),
            None => {}
        }
        if stdout.overflowed {
            return Err(EngineOutputError::StdoutTooLarge);
        }
        if stderr.overflowed {
            return Err(EngineOutputError::StderrTooLarge);
        }
        self.control
            .complete(status.success())
            .map_err(|_| EngineOutputError::Io)?;
        Ok(EngineOutput {
            status,
            stdout: stdout.bytes,
            stderr: stderr.bytes,
        })
    }

    fn join_drains(&mut self) {
        if let Some(stdout) = self.stdout.as_mut() {
            let _ = stdout.join();
        }
        if let Some(stderr) = self.stderr.as_mut() {
            let _ = stderr.join();
        }
    }
}

impl Drop for EngineChild {
    fn drop(&mut self) {
        self.control.terminate();
        self.join_drains();
        let _ = self.control.complete(false);
    }
}

#[derive(Clone)]
pub struct Engine {
    program: OsString,
    args: Vec<OsString>,
    config_path: PathBuf,
    mailbox_operation_gate: Arc<Mutex<MailboxOperationState>>,
    admission_binding: Arc<Mutex<Option<AdmissionBinding>>>,
    request_timeout: Option<Duration>,
    operation_deadline: Option<Instant>,
    cancellations: Vec<CancellationToken>,
    #[cfg(test)]
    test_environment: Vec<(OsString, OsString)>,
}

#[derive(Debug, Default)]
struct MailboxOperationState {
    revision: u64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct WatchedSender {
    pub email: String,
    pub name: Option<String>,
    pub admission_active: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct VendorAddress {
    pub address: String,
    pub watched: bool,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct Vendor {
    pub vendor_id: String,
    pub display_name: String,
    pub addresses: Vec<VendorAddress>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub notice: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct VendorDeleted {
    pub deleted: bool,
    pub vendor_id: String,
    pub addresses: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub notice: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct InboxAttachment {
    pub part_id: String,
    pub attachment_id: Option<String>,
    pub filename: String,
    pub media_type: String,
    pub byte_size: u64,
    #[serde(default)]
    pub capability_results: Vec<AttachmentCapabilityResult>,
    #[serde(default)]
    pub automation_fires: Vec<AutomationFireProjection>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AutomationFireProjection {
    pub fire_id: String,
    pub rule_id: String,
    pub rule_version: u64,
    pub state: String,
    pub state_version: u64,
    pub reason: Option<String>,
    pub job_id: Option<String>,
    pub prepared_identity_sha256: Option<String>,
    pub updated_at: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AttachmentCapabilityResult {
    #[serde(default)]
    pub required_manifest_features: Vec<String>,
    #[serde(default)]
    pub job_id: Option<String>,
    pub capability_id: String,
    pub capability_version: String,
    #[serde(default)]
    pub protocol_version: Option<u32>,
    #[serde(default)]
    pub provider: Option<ConnectProviderIdentity>,
    #[serde(default)]
    pub parameters: BTreeMap<String, Value>,
    pub status: String,
    #[serde(default)]
    pub dispatch_state: Option<String>,
    #[serde(default)]
    pub queue_ahead: Option<u64>,
    #[serde(default)]
    pub next_attempt_at: Option<String>,
    #[serde(default)]
    pub dispatch_error: Option<EngineError>,
    pub updated_at: String,
    pub summary: Option<ConnectSummary>,
    #[serde(default)]
    pub outputs: Vec<ConnectOutputMetadata>,
    pub error: Option<EngineError>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectSummary {
    pub summary_version: String,
    pub text: String,
    pub warnings: Vec<ConnectWarning>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectWarning {
    pub code: String,
    pub message: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectProviderIdentity {
    pub app_id: String,
    pub version: String,
    pub instance_id: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectProvider {
    pub app_id: String,
    pub name: String,
    pub version: String,
    pub instance_id: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectCapabilityRef {
    pub id: String,
    pub version: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectAction {
    pub label: String,
    pub description: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectAcceptedArtifact {
    pub media_type: String,
    pub max_bytes: u64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectParameter {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub fixed_value: Option<Value>,
    pub name: String,
    pub value_type: String,
    pub required: bool,
    pub label: String,
    pub description: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectEffects {
    pub external: bool,
    pub confirmation_required: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectCapabilityDeclaration {
    pub id: String,
    pub version: String,
    pub action: ConnectAction,
    pub accepts: Vec<ConnectAcceptedArtifact>,
    pub produces: Vec<String>,
    pub parameters: Vec<ConnectParameter>,
    pub effects: ConnectEffects,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectCapability {
    #[serde(default)]
    pub acknowledged_manifest_features: Vec<String>,
    pub protocol_version: u32,
    pub provider: ConnectProvider,
    pub capability: ConnectCapabilityDeclaration,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectOutputMetadata {
    pub artifact_id: String,
    pub media_type: String,
    pub display_name: String,
    pub byte_size: u64,
    pub sha256: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectDiagnostic {
    pub code: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectCapabilities {
    pub items: Vec<ConnectCapability>,
    pub diagnostic: Option<ConnectDiagnostic>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ConnectEntitlementState {
    Active,
    AuthorityUnavailable,
    Missing,
    Invalid,
    NotYetValid,
    Expired,
    FeatureMissing,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectEntitlementStatus {
    pub state: ConnectEntitlementState,
    pub active: bool,
    #[serde(default)]
    pub automations_active: bool,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum CalendarConsentProfile {
    Read,
    Proposal,
    Write,
}

impl CalendarConsentProfile {
    fn as_str(self) -> &'static str {
        match self {
            Self::Read => "read",
            Self::Proposal => "proposal",
            Self::Write => "write",
        }
    }

    fn expected_scope(self) -> &'static str {
        match self {
            Self::Read => "Calendars.Read",
            Self::Proposal => "Calendars.Read.Shared",
            Self::Write => "Calendars.ReadWrite",
        }
    }
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum CalendarConsentState {
    NotRequested,
    ConsentPending,
    Ready,
    Rejected,
    Revoked,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct CalendarConsentStatus {
    pub account_id: String,
    pub available: bool,
    pub entitlement_active: bool,
    pub profile: CalendarConsentProfile,
    pub scope: String,
    pub state: CalendarConsentState,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectInvocationResult {
    #[serde(default)]
    pub required_manifest_features: Vec<String>,
    pub protocol_version: u32,
    pub job_id: String,
    pub provider: ConnectProviderIdentity,
    pub capability: ConnectCapabilityRef,
    pub status: String,
    pub outputs: Vec<ConnectOutputMetadata>,
    #[serde(default)]
    pub dispatch_state: Option<String>,
    #[serde(default)]
    pub queue_ahead: Option<u64>,
    #[serde(default)]
    pub next_attempt_at: Option<String>,
    #[serde(default)]
    pub dispatch_error: Option<EngineError>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectQueueItem {
    pub job_id: String,
    pub job_status: String,
    pub dispatch_state: String,
    pub outcome: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectQueuePump {
    pub items: Vec<ConnectQueueItem>,
    pub next_wake_unix_ms: Option<u64>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConnectOutputView {
    pub job_id: String,
    pub output: ConnectOutputMetadata,
    pub presentation: ConnectOutputPresentation,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum ConnectOutputPresentation {
    DocumentSummary { summary: ConnectSummary },
    Text { text: String },
    Opaque,
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct ExportedCapabilityOutput {
    pub job_id: String,
    pub output: ConnectOutputMetadata,
    pub path: PathBuf,
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct ExportedAttachment {
    pub filename: String,
    pub path: PathBuf,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct CalendarProposalPreview {
    pub run_id: String,
    pub state: String,
    pub state_version: i64,
    pub proposal_version: i64,
    pub proposal_sha256: String,
    pub status: String,
    pub provider: String,
    pub account_id: String,
    pub account_display_name: String,
    pub account_address: Option<String>,
    pub subject: String,
    pub attendees: Vec<String>,
    pub start: Option<String>,
    pub end: Option<String>,
    pub timezone: Option<String>,
    pub suggestion_reason: Option<String>,
    pub empty_reason: Option<String>,
    pub observed_at: String,
    pub expires_at: Option<String>,
    pub write_status: Option<String>,
    pub graph_event_id: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct CalendarWriteOutcome {
    pub run_id: String,
    pub state_version: i64,
    pub transaction_id: String,
    pub status: String,
    pub failure_code: Option<String>,
    pub graph_event_id: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct CalendarDecisionResult {
    #[serde(default)]
    pub calendar_write_outcome: Option<CalendarWriteOutcome>,
    pub run_id: String,
    pub state: String,
    pub state_version: i64,
    pub failure_code: Option<String>,
    pub graph_event_id: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AutomationRuleSummary {
    pub rule_id: String,
    pub version: i64,
    pub enabled: bool,
    pub system: bool,
    pub valid: bool,
    pub name: Option<String>,
    pub invalid_reason: Option<String>,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct AutomationRuleDetail {
    #[serde(default)]
    pub selection: Option<Value>,
    pub summary: AutomationRuleSummary,
    // Python's strict rule schema owns definition admission and canonicalization.
    pub definition: Option<Value>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct AutomationRuleResult {
    pub rule: AutomationRuleDetail,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AutomationRuleDeleted {
    pub rule_id: String,
    pub version: i64,
    pub deleted: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AutomationRules {
    pub revision: i64,
    pub rules: Vec<AutomationRuleSummary>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct PreparedAutomationRule {
    pub definition: Value,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AutomationDecisionResult {
    pub fire_id: String,
    pub state: String,
    pub state_version: i64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum InboxAdmissionKind {
    ExactSender,
    VendorAddress,
    VendorDomain,
    SentToVendor,
    ThreadFollow,
    GmailUserLabel,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct InboxAdmission {
    pub kind: InboxAdmissionKind,
    pub selector_id: String,
    pub display_name: Option<String>,
    pub admitted_at: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct InboxItem {
    pub message_id: String,
    pub thread_entry_ref: InboxMessageRef,
    #[serde(default = "default_mail_provider")]
    pub provider: String,
    #[serde(default = "default_mail_account_id")]
    pub account_id: String,
    pub received_at: String,
    pub sender: String,
    pub sender_name: Option<String>,
    pub subject: String,
    pub status: String,
    pub analysis_at: Option<String>,
    #[serde(default)]
    pub category: Option<String>,
    pub priority: Option<String>,
    pub summary: Option<String>,
    pub action_required: Option<i64>,
    pub suggested_action: Option<String>,
    pub deadline_text: Option<String>,
    pub deadline_iso: Option<String>,
    pub confidence: Option<f64>,
    pub attempts: i64,
    pub next_retry_at: Option<String>,
    pub analysis_retryable: Option<bool>,
    pub analysis_error_code: Option<String>,
    pub analysis_retry_after_seconds: Option<u64>,
    pub fallback_notified_at: Option<String>,
    pub notified_at: Option<String>,
    pub last_error: Option<String>,
    #[serde(default)]
    pub body_truncated: Option<bool>,
    #[serde(default)]
    pub body_analyzed_chars: Option<u64>,
    #[serde(default)]
    pub body_source_chars: Option<u64>,
    #[serde(default)]
    pub attachments: Vec<InboxAttachment>,
    #[serde(default)]
    pub calendar_proposal: Option<CalendarProposalPreview>,
    #[serde(default)]
    pub calendar_write_outcome: Option<CalendarWriteOutcome>,
    #[serde(default)]
    pub admission: Option<InboxAdmission>,
}

impl InboxItem {
    fn has_own_origin(&self) -> bool {
        !self.message_id.is_empty()
            && self.thread_entry_ref.message_id == self.message_id
            && self.thread_entry_ref.provider == self.provider
            && self.thread_entry_ref.account_id == self.account_id
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct InboxQuery {
    pub limit: u16,
    pub cursor: Option<String>,
    pub provider: Option<String>,
    pub account_id: Option<String>,
    pub sender: Option<String>,
    pub sender_query: Option<String>,
    pub priority: Option<String>,
    pub category: Option<String>,
    pub status: Option<String>,
    pub keyword: Option<String>,
}

fn default_mail_provider() -> String {
    "gmail".into()
}

fn default_mail_account_id() -> String {
    "gmail-default".into()
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct InboxPage {
    pub items: Vec<InboxItem>,
    pub next_cursor: Option<String>,
}

// Unlike an ordinary Option, these nullable fields must be present on the wire.
// In particular, omitted identity must never become the unresolved legacy bucket.
fn present_nullable<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    Option::<T>::deserialize(deserializer)
}

// Optional when absent, but an explicitly null guard must not become no guard.
fn present_nonnull<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    T::deserialize(deserializer).map(Some)
}

fn present_null<'de, D>(deserializer: D) -> Result<(), D::Error>
where
    D: serde::Deserializer<'de>,
{
    <()>::deserialize(deserializer)
}

fn thread_page_limit() -> u16 {
    25
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct ThreadRef {
    pub provider: String,
    pub account_id: String,
    #[serde(deserialize_with = "present_nullable")]
    pub mailbox_identity_key: Option<String>,
    pub thread_key: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct InboxMessageRef {
    pub provider: String,
    pub account_id: String,
    #[serde(deserialize_with = "present_nullable")]
    pub mailbox_identity_key: Option<String>,
    pub message_id: String,
}

impl InboxMessageRef {
    fn matches_scope(&self, thread: &ThreadRef) -> bool {
        self.provider == thread.provider
            && self.account_id == thread.account_id
            && self.mailbox_identity_key == thread.mailbox_identity_key
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct InboxThreadSelector {
    pub thread_ref: ThreadRef,
    pub message_ref: InboxMessageRef,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ThreadResolveQuery {
    Choice {
        message_ref: InboxMessageRef,
        vendor_id: String,
    },
    Candidates {
        message_ref: InboxMessageRef,
        #[serde(default = "thread_page_limit")]
        limit: u16,
        cursor: Option<String>,
    },
}

impl ThreadResolveQuery {
    fn origin(&self) -> &InboxMessageRef {
        match self {
            Self::Choice { message_ref, .. } | Self::Candidates { message_ref, .. } => message_ref,
        }
    }

    fn vendor(&self) -> Option<&str> {
        match self {
            Self::Choice { vendor_id, .. } => Some(vendor_id),
            Self::Candidates { .. } => None,
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadListQuery {
    pub vendor_id: String,
    pub provider: Option<String>,
    pub account_id: Option<String>,
    #[serde(default = "thread_page_limit")]
    pub limit: u16,
    pub cursor: Option<String>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ThreadCopiesQuery {
    Vendor {
        vendor_id: String,
        thread_ref: ThreadRef,
        #[serde(
            default,
            deserialize_with = "present_nonnull",
            skip_serializing_if = "Option::is_none"
        )]
        inbox_message: Option<InboxMessageRef>,
        message_id: String,
        copy_ref: Option<String>,
        #[serde(default = "thread_page_limit")]
        limit: u16,
        cursor: Option<String>,
    },
    Inbox {
        inbox_thread: InboxThreadSelector,
        message_id: String,
        copy_ref: Option<String>,
        #[serde(default = "thread_page_limit")]
        limit: u16,
        cursor: Option<String>,
    },
}

impl ThreadCopiesQuery {
    fn inventory(&self) -> bool {
        match self {
            Self::Vendor { copy_ref, .. } | Self::Inbox { copy_ref, .. } => copy_ref.is_some(),
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ThreadRelation {
    Owned,
    Linked,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum NonVendorRelation {
    NonVendor,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadVendor {
    pub vendor_id: String,
    pub display_name: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadItem {
    pub thread_ref: ThreadRef,
    pub relation: ThreadRelation,
    pub owner_vendor: ThreadVendor,
    pub subject: String,
    #[serde(deserialize_with = "present_nullable")]
    pub latest_received_at: Option<String>,
    pub message_count: u64,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NonVendorThreadItem {
    pub thread_ref: ThreadRef,
    pub relation: NonVendorRelation,
    #[serde(deserialize_with = "present_null")]
    pub owner_vendor: (),
    pub subject: String,
    #[serde(deserialize_with = "present_nullable")]
    pub latest_received_at: Option<String>,
    pub message_count: u64,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum ResolvedThreadContext {
    Vendor {
        vendor: ThreadVendor,
        thread: ThreadItem,
    },
    NonVendor {
        thread: NonVendorThreadItem,
    },
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "state", rename_all = "snake_case", deny_unknown_fields)]
pub enum ThreadResolveResult {
    Resolved {
        message_ref: InboxMessageRef,
        context: ResolvedThreadContext,
    },
    ChooseVendor {
        message_ref: InboxMessageRef,
        thread_ref: ThreadRef,
        owner_vendor: ThreadVendor,
        items: Vec<ThreadVendor>,
        #[serde(deserialize_with = "present_nullable")]
        next_cursor: Option<String>,
    },
}

fn vendor_relation_matches(relation: &ThreadRelation, vendor: &str, owner: &ThreadVendor) -> bool {
    match relation {
        ThreadRelation::Owned => vendor == owner.vendor_id,
        ThreadRelation::Linked => vendor != owner.vendor_id,
    }
}

impl ThreadResolveResult {
    fn valid_for(&self, query: &ThreadResolveQuery) -> bool {
        match self {
            Self::Resolved {
                message_ref,
                context,
            } => {
                message_ref == query.origin()
                    && match context {
                        ResolvedThreadContext::Vendor { vendor, thread } => {
                            message_ref.matches_scope(&thread.thread_ref)
                                && query
                                    .vendor()
                                    .is_none_or(|selected| selected == vendor.vendor_id)
                                && vendor_relation_matches(
                                    &thread.relation,
                                    &vendor.vendor_id,
                                    &thread.owner_vendor,
                                )
                        }
                        ResolvedThreadContext::NonVendor { thread } => {
                            query.vendor().is_none()
                                && message_ref.matches_scope(&thread.thread_ref)
                        }
                    }
            }
            Self::ChooseVendor {
                message_ref,
                thread_ref,
                ..
            } => {
                query.vendor().is_none()
                    && message_ref == query.origin()
                    && message_ref.matches_scope(thread_ref)
            }
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadPage {
    pub items: Vec<ThreadItem>,
    #[serde(deserialize_with = "present_nullable")]
    pub next_cursor: Option<String>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadCopy {
    pub copy_ref: String,
    pub locations: Vec<String>,
    #[serde(deserialize_with = "present_nullable")]
    pub summary: Option<String>,
    pub attachment_count: u64,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadInventory {
    pub part_id: String,
    pub filename: String,
    pub media_type: String,
    #[serde(deserialize_with = "present_nullable")]
    pub byte_size: Option<u64>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadCopyPage<T> {
    pub thread_ref: ThreadRef,
    pub message_id: String,
    pub items: Vec<T>,
    #[serde(deserialize_with = "present_nullable")]
    pub next_cursor: Option<String>,
}

// The selector determines the decode type. Never infer it from an empty page,
// or accept a mixture of copy and inventory rows through an untagged item union.
#[derive(Debug, Serialize)]
#[serde(untagged)]
pub enum ThreadCopiesResult {
    Copies(ThreadCopyPage<ThreadCopy>),
    Inventory(ThreadCopyPage<ThreadInventory>),
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ThreadMessagesQuery {
    Vendor {
        vendor_id: String,
        thread_ref: ThreadRef,
        #[serde(
            default,
            deserialize_with = "present_nonnull",
            skip_serializing_if = "Option::is_none"
        )]
        inbox_message: Option<InboxMessageRef>,
        #[serde(default = "thread_page_limit")]
        limit: u16,
        cursor: Option<String>,
        #[serde(
            default,
            deserialize_with = "present_nonnull",
            skip_serializing_if = "Option::is_none"
        )]
        include_inbox_actions: Option<bool>,
    },
    Inbox {
        inbox_thread: InboxThreadSelector,
        #[serde(default = "thread_page_limit")]
        limit: u16,
        cursor: Option<String>,
        #[serde(
            default,
            deserialize_with = "present_nonnull",
            skip_serializing_if = "Option::is_none"
        )]
        include_inbox_actions: Option<bool>,
    },
}

impl ThreadMessagesQuery {
    fn action_selection(&self) -> Result<Option<(&ThreadRef, &InboxMessageRef)>, EngineError> {
        match self {
            Self::Inbox {
                inbox_thread,
                include_inbox_actions: Some(true),
                ..
            } => Ok(Some((&inbox_thread.thread_ref, &inbox_thread.message_ref))),
            Self::Vendor {
                thread_ref,
                inbox_message,
                include_inbox_actions: Some(true),
                ..
            } => inbox_message
                .as_ref()
                .map(|origin| Some((thread_ref, origin)))
                .ok_or_else(|| {
                    EngineError::host(
                        "invalid_request",
                        "Inbox action data requires an Inbox origin",
                    )
                }),
            _ => Ok(None),
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ThreadBodyQuery {
    Vendor {
        vendor_id: String,
        thread_ref: ThreadRef,
        #[serde(
            default,
            deserialize_with = "present_nonnull",
            skip_serializing_if = "Option::is_none"
        )]
        inbox_message: Option<InboxMessageRef>,
        message_id: String,
    },
    Inbox {
        inbox_thread: InboxThreadSelector,
        message_id: String,
    },
}

// Matches mime.MAX_STORED_BODY_CHARS; counts are Unicode scalar values, not bytes.
const MAX_THREAD_BODY_CHARS: u64 = 200_000;

fn valid_thread_body_lengths(stored: u64, source: u64) -> bool {
    stored <= MAX_THREAD_BODY_CHARS && source >= stored
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "state", rename_all = "snake_case", deny_unknown_fields)]
pub enum ThreadBodyState {
    Stored {
        stored_chars: u64,
        source_chars: u64,
    },
    Pending {},
    SourceGone {},
    OutsideFolders {},
    RemovalPending {},
    MailboxIdentityUnavailable {},
    NotFollowed {},
}

impl ThreadBodyState {
    fn valid(&self) -> bool {
        match self {
            Self::Stored {
                stored_chars,
                source_chars,
            } => valid_thread_body_lengths(*stored_chars, *source_chars),
            _ => true,
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "state", rename_all = "snake_case", deny_unknown_fields)]
pub enum ThreadBody {
    Stored {
        text: String,
        stored_chars: u64,
        source_chars: u64,
    },
    Pending {},
    SourceGone {},
    OutsideFolders {},
    RemovalPending {},
    MailboxIdentityUnavailable {},
    NotFollowed {},
}

impl ThreadBody {
    fn valid(&self) -> bool {
        match self {
            Self::Stored {
                text,
                stored_chars,
                source_chars,
            } => {
                valid_thread_body_lengths(*stored_chars, *source_chars)
                    && text
                        .chars()
                        .take(MAX_THREAD_BODY_CHARS as usize + 1)
                        .count() as u64
                        == *stored_chars
            }
            _ => true,
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ThreadDirection {
    Inbound,
    Outbound,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged, deny_unknown_fields)]
pub enum ThreadContext {
    Vendor {
        thread_ref: ThreadRef,
        relation: ThreadRelation,
        owner_vendor: ThreadVendor,
        subject: String,
        history_notice: String,
    },
    NonVendor {
        thread_ref: ThreadRef,
        relation: NonVendorRelation,
        #[serde(deserialize_with = "present_null")]
        owner_vendor: (),
        subject: String,
        history_notice: String,
    },
}

impl ThreadContext {
    fn reference(&self) -> &ThreadRef {
        match self {
            Self::Vendor { thread_ref, .. } | Self::NonVendor { thread_ref, .. } => thread_ref,
        }
    }

    fn valid_for(&self, query: &ThreadMessagesQuery) -> bool {
        match (self, query) {
            (
                Self::Vendor {
                    relation,
                    owner_vendor,
                    ..
                },
                ThreadMessagesQuery::Vendor { vendor_id, .. },
            ) => vendor_relation_matches(relation, vendor_id, owner_vendor),
            (Self::NonVendor { .. }, ThreadMessagesQuery::Inbox { .. }) => true,
            _ => false,
        }
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadMessage {
    pub message_id: String,
    pub subject: String,
    pub direction: ThreadDirection,
    pub sender: String,
    #[serde(deserialize_with = "present_nullable")]
    pub sender_name: Option<String>,
    #[serde(deserialize_with = "present_nullable")]
    pub attributed_vendor: Option<ThreadVendor>,
    #[serde(deserialize_with = "present_nullable")]
    pub received_at: Option<String>,
    pub body_state: ThreadBodyState,
    pub copy_count: u64,
    #[serde(
        default,
        deserialize_with = "present_nullable_slot",
        skip_serializing_if = "Option::is_none"
    )]
    pub inbox_action: Option<Option<InboxItem>>,
}

// An omitted field is ordinary metadata. An explicit null is a content-only
// email in a page that requested action data.
fn present_nullable_slot<'de, D, T>(deserializer: D) -> Result<Option<Option<T>>, D::Error>
where
    D: serde::Deserializer<'de>,
    T: Deserialize<'de>,
{
    present_nullable(deserializer).map(Some)
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadMessagePage {
    pub thread: ThreadContext,
    pub items: Vec<ThreadMessage>,
    #[serde(deserialize_with = "present_nullable")]
    pub next_cursor: Option<String>,
}

impl ThreadMessagePage {
    fn has_valid_action_records(&self, selection: Option<(&ThreadRef, &InboxMessageRef)>) -> bool {
        let Some((requested, origin)) = selection else {
            return self.items.iter().all(|item| item.inbox_action.is_none());
        };
        let resolved = self.thread.reference();
        // Python owns same-mailbox IMAP alias resolution. Other providers retain
        // the requested thread key.
        if !origin.matches_scope(requested)
            || !origin.matches_scope(resolved)
            || resolved.thread_key.is_empty()
            || (requested.provider != "imap" && resolved.thread_key != requested.thread_key)
        {
            return false;
        }
        let mut seen = BTreeSet::new();
        self.items.iter().all(|item| {
            !item.message_id.is_empty()
                && seen.insert(&item.message_id)
                && match &item.inbox_action {
                    None => false,
                    Some(None) => true,
                    Some(Some(record)) => {
                        record.has_own_origin()
                            && record.message_id == item.message_id
                            && record.thread_entry_ref.matches_scope(resolved)
                    }
                }
        })
    }
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ThreadBodyResponse {
    pub thread_ref: ThreadRef,
    pub message_id: String,
    pub body: ThreadBody,
}

#[derive(Debug, Deserialize, Serialize, PartialEq)]
pub struct CertificateExpiryLedger {
    pub items: Vec<Value>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum InboxRemovalOutcome {
    Completed,
    Deferred,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct InboxRemovalResult {
    pub request_id: String,
    pub intent_ids: Vec<String>,
    pub outcome: InboxRemovalOutcome,
    pub requested: u64,
    pub completed: u64,
    pub pending: u64,
    pub message: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct InboxRemovalPrepared {
    pub request_id: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct InboxDeletion {
    pub deleted: bool,
    pub message_id: String,
    #[serde(flatten)]
    pub removal: InboxRemovalResult,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct InboxClear {
    pub deleted: u64,
    #[serde(flatten)]
    pub removal: InboxRemovalResult,
}

fn inbox_removal_payload(kind: Option<String>, message_id: Option<String>) -> Value {
    let mut payload = json!({});
    if let Some(kind) = kind {
        payload["kind"] = json!(kind);
    }
    if let Some(message_id) = message_id {
        payload["message_id"] = json!(message_id);
    }
    payload
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct HealthStatus {
    pub database: DatabaseHealth,
    pub gmail: GmailHealth,
    pub last_check: Option<String>,
    pub local_model: LocalModelHealth,
    pub mail: MailAccounts,
    pub notifications: NotificationHealth,
    pub production_check_supported: bool,
    pub watchlist_count: u64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct DatabaseHealth {
    pub ok: bool,
    pub initialized: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailHealth {
    pub credentials_configured: bool,
    pub connected: bool,
    pub label_watch_configured: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailAuthorization {
    pub baseline_initialized: bool,
    pub connected: bool,
    #[serde(default)]
    pub mailbox_operation_revision: u64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct MailProviderStatus {
    pub provider: String,
    pub display_name: String,
    pub connection_available: bool,
    #[serde(default = "browser_oauth_connection_method")]
    pub connection_method: String,
    #[serde(default)]
    pub multiple_accounts: bool,
}

fn browser_oauth_connection_method() -> String {
    "browser_oauth".to_owned()
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct MailAccountStatus {
    pub provider: String,
    pub account_id: String,
    pub display_name: String,
    pub address: Option<String>,
    pub connected: bool,
    pub active: bool,
    pub last_check: Option<String>,
    /// Whether the account's Sent folder is in scope: `available`, `unavailable`,
    /// or `not_polled` (thread view contract, D-scope). Absent from older engines.
    #[serde(default)]
    pub sent_scope: Option<String>,
    #[serde(default)]
    pub sent_poll_failure: Option<String>,
    #[serde(default)]
    pub source_lock_notice: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct MailAccounts {
    pub providers: Vec<MailProviderStatus>,
    pub accounts: Vec<MailAccountStatus>,
    #[serde(default)]
    pub mailbox_operation_revision: u64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailLabelCatalogItem {
    pub label_id: String,
    pub display_name: String,
    pub selected: bool,
    pub selector_id: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailLabelCatalog {
    pub provider: String,
    pub account_id: String,
    pub revision: u64,
    pub items: Vec<GmailLabelCatalogItem>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum GmailLabelCatalogState {
    Current,
    Unavailable,
    InvalidCatalog,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum GmailLabelSelectorStatus {
    Active,
    Deleted,
    NotUser,
    IdentityMismatch,
    ValidationUnavailable,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailLabelSelector {
    pub selector_id: String,
    pub label_id: String,
    pub display_name: String,
    pub status: GmailLabelSelectorStatus,
    pub admission_active: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailLabelSelectors {
    pub provider: String,
    pub account_id: String,
    pub revision: u64,
    pub catalog_state: GmailLabelCatalogState,
    pub items: Vec<GmailLabelSelector>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailLabelSelectorAdded {
    pub revision: u64,
    pub item: GmailLabelSelector,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct GmailLabelSelectorRemoved {
    pub revision: u64,
    pub removed_selector_id: String,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "lowercase")]
pub enum MailServerSecurity {
    Tls,
    Starttls,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct MailServerConnection {
    pub email_address: String,
    pub host: String,
    pub port: u16,
    pub security: MailServerSecurity,
    pub username: String,
    pub password: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ca_file: Option<String>,
    /// A Sent folder name for IMAP servers that list no `\Sent` folder.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sent_folder: Option<String>,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct MailAccountResult {
    pub account: MailAccountStatus,
    #[serde(default)]
    pub baseline_initialized: Option<bool>,
    #[serde(default)]
    pub mailbox_operation_revision: u64,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct LocalModelHealth {
    pub authentication_required: bool,
    pub detail: String,
    pub endpoint: String,
    pub model: String,
    pub ok: bool,
    pub token_configured: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct NotificationHealth {
    pub delivery: String,
    pub enabled: bool,
    pub host_delivery_ready: bool,
    pub ntfy_configured: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct CheckResult {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mailbox_poll_state: Option<String>,
    pub active: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
    pub discovered: u64,
    pub summarized: u64,
    pub fallback_notified: u64,
    pub purged: u64,
    pub stale_cursor_recovered: bool,
    pub pending_notifications: u64,
    #[serde(default)]
    pub automation_processed: u64,
    #[serde(default)]
    pub automation_review_required: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recovery_pending: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recovery_state: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recovery_failure_code: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub recovery_next_retry_at: Option<String>,
}

#[derive(Debug)]
pub(crate) struct MailboxCheckResult {
    pub check: CheckResult,
    pub mailbox_operation_revision: u64,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct NotificationIntent {
    pub analysis_at: Option<String>,
    pub body: String,
    pub kind: String,
    pub message_id: String,
    pub priority: String,
    #[serde(default)]
    pub revision: Option<String>,
    #[serde(default)]
    pub subject_id: Option<String>,
    #[serde(default)]
    pub subject_type: Option<String>,
    pub title: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct LocalModelSettings {
    #[serde(default)]
    pub editable: bool,
    pub endpoint: String,
    pub model: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct EngineSettings {
    pub local_model: LocalModelSettings,
    pub notifications_enabled: bool,
    pub poll_interval_minutes: u64,
    pub polling_supported: bool,
    pub retention_days: u64,
    #[serde(default)]
    pub timezone: String,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct AdmissionToken {
    pub version: u8,
    pub revision: String,
    pub identity: String,
}

pub(crate) type AdmissionErrorObserver =
    Arc<dyn Fn(&AdmissionToken, &EngineError) + Send + Sync + 'static>;

#[derive(Clone)]
struct AdmissionBinding {
    lease: AdmissionLease,
    token: AdmissionToken,
    observer: AdmissionErrorObserver,
}

impl AdmissionToken {
    fn is_valid(&self) -> bool {
        fn is_sha256(value: &str) -> bool {
            value.strip_prefix("sha256:").is_some_and(|digest| {
                digest.len() == 64
                    && digest
                        .bytes()
                        .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
            })
        }

        self.version == 1 && is_sha256(&self.revision) && is_sha256(&self.identity)
    }
}

#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct AdmissionSnapshot {
    #[serde(default)]
    pub desktop_initialization_receipt: Option<String>,
    pub settings: EngineSettings,
    pub token: AdmissionToken,
}

#[derive(Deserialize)]
struct AdmissionComparison {
    current: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct ConfigInitialization {
    pub created: bool,
    pub desktop_initialization_receipt: String,
    pub settings: EngineSettings,
}

#[derive(Clone, Debug, Deserialize, PartialEq, Eq)]
#[serde(tag = "state", rename_all = "snake_case")]
pub enum NtfyDisclosureStatus {
    Missing,
    NormalAdmission,
    AcknowledgementRequired { expected_revision: String },
    ManualRepairRequired,
}

#[derive(Deserialize)]
struct NtfyDisclosureAcknowledgement {
    acknowledged: bool,
}

#[derive(Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct EngineError {
    pub code: String,
    pub message: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub retryable: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mailbox_operation_revision: Option<u64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ConfigInitializationFailureClass {
    Definitive,
    OutcomeUnknown,
}

#[derive(Clone, Copy)]
enum EngineRequestCommitRisk {
    None,
    ConfigInitialization,
}

#[derive(Serialize)]
struct EngineRequest<'a> {
    protocol: u8,
    operation: &'a str,
    config_path: String,
    payload: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    admission_token: Option<AdmissionToken>,
}

fn operation_requires_admission_token(operation: &str) -> bool {
    matches!(
        operation,
        "host.operation_lock"
            | "watcher.check"
            | "connect.queue.pump"
            | "notifications.pending"
            | "notifications.pending_under_host_lock"
            | "notifications.count_under_host_lock"
            | "notifications.ack"
    )
}

#[derive(Deserialize)]
struct EngineEnvelope<T> {
    protocol: u8,
    ok: bool,
    operation: Option<String>,
    data: Option<T>,
    error: Option<EngineError>,
}

#[derive(Deserialize)]
struct SenderItems {
    items: Vec<WatchedSender>,
}

#[derive(Deserialize)]
struct SenderItem {
    item: WatchedSender,
}

#[derive(Deserialize)]
struct VendorItems {
    items: Vec<Vendor>,
}

#[derive(Deserialize)]
struct VendorItem {
    item: Vendor,
    notice: Option<String>,
}

#[derive(Deserialize)]
struct NotificationItems {
    items: Vec<NotificationIntent>,
}

#[derive(Deserialize)]
struct NotificationCount {
    count: u64,
}

#[derive(Deserialize)]
struct NotificationAcknowledgement {
    status: String,
}

#[derive(Deserialize)]
struct OperationLockLocation {
    path: PathBuf,
}

#[derive(Deserialize)]
struct AnalysisRequeue {
    status: String,
}

impl EngineError {
    pub(crate) fn host(code: &str, message: impl Into<String>) -> Self {
        Self {
            code: code.to_owned(),
            message: message.into(),
            retryable: None,
            mailbox_operation_revision: None,
        }
    }

    fn requires_admission_revocation(&self) -> bool {
        matches!(self.code.as_str(), "conflict" | "configuration_error")
    }

    fn for_frontend(self) -> Self {
        if self.code == "configuration_error" {
            return Self {
                message: "Watcher configuration is missing or invalid; inspect desktop logs"
                    .to_owned(),
                ..self
            };
        }
        self
    }

    pub(crate) fn config_initialization_failure_class(&self) -> ConfigInitializationFailureClass {
        if self.code == "outcome_unknown" {
            ConfigInitializationFailureClass::OutcomeUnknown
        } else {
            ConfigInitializationFailureClass::Definitive
        }
    }
}

impl EngineRequestCommitRisk {
    fn map_post_dispatch(self, error: EngineError) -> EngineError {
        match self {
            Self::None => error,
            Self::ConfigInitialization => EngineError::host(
                "outcome_unknown",
                "Watcher configuration initialization may have completed; refresh admission before retrying",
            ),
        }
    }
}

#[cfg(windows)]
fn startup_proof_mark(
    request_id: u64,
    operation: &str,
    phase: &str,
    pid: u32,
    budget_ns: Option<u128>,
) {
    use windows_sys::Win32::System::Performance::QueryPerformanceCounter;

    let mut qpc = 0;
    // SAFETY: qpc is writable for the duration of the Win32 call.
    if unsafe { QueryPerformanceCounter(&mut qpc) } != 0 {
        let budget_ns = budget_ns.unwrap_or(0);
        eprintln!("startup proof: {request_id} {operation} {phase} {pid} {qpc} {budget_ns}");
    }
}

impl Engine {
    pub fn for_app(app: &AppHandle) -> Result<Self, Box<dyn std::error::Error>> {
        let config_path = std::env::var_os("EOM_EMAIL_WATCHER_CONFIG")
            .map(PathBuf::from)
            .unwrap_or(default_config_path(&app.path().home_dir()?));

        if let Some(program) = std::env::var_os("EOM_EMAIL_ENGINE_BIN") {
            return Ok(Self {
                program,
                args: Vec::new(),
                config_path,
                mailbox_operation_gate: Arc::new(Mutex::new(MailboxOperationState::default())),
                admission_binding: Arc::new(Mutex::new(None)),
                request_timeout: None,
                operation_deadline: None,
                cancellations: Vec::new(),
                #[cfg(test)]
                test_environment: Vec::new(),
            });
        }

        let sidecar: Command = app.shell().sidecar("eom-mail-engine")?.into();
        let packaged_program = sidecar.get_program().to_os_string();
        if Path::new(&packaged_program).is_file() {
            return Ok(Self {
                program: packaged_program,
                args: sidecar.get_args().map(OsString::from).collect(),
                config_path,
                mailbox_operation_gate: Arc::new(Mutex::new(MailboxOperationState::default())),
                admission_binding: Arc::new(Mutex::new(None)),
                request_timeout: None,
                operation_deadline: None,
                cancellations: Vec::new(),
                #[cfg(test)]
                test_environment: Vec::new(),
            });
        }

        let project_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .ok_or("desktop project must remain inside the watcher repository")?;
        Ok(Self {
            program: OsString::from("uv"),
            args: vec![
                OsString::from("run"),
                OsString::from("--project"),
                project_root.as_os_str().to_owned(),
                OsString::from("eom-mail-engine"),
            ],
            config_path,
            mailbox_operation_gate: Arc::new(Mutex::new(MailboxOperationState::default())),
            admission_binding: Arc::new(Mutex::new(None)),
            request_timeout: None,
            operation_deadline: None,
            cancellations: Vec::new(),
            #[cfg(test)]
            test_environment: Vec::new(),
        })
    }

    #[cfg(test)]
    pub(crate) fn with_command(
        program: impl Into<OsString>,
        args: Vec<OsString>,
        config_path: PathBuf,
    ) -> Self {
        Self {
            program: program.into(),
            args,
            config_path,
            mailbox_operation_gate: Arc::new(Mutex::new(MailboxOperationState::default())),
            admission_binding: Arc::new(Mutex::new(None)),
            request_timeout: None,
            operation_deadline: None,
            cancellations: Vec::new(),
            test_environment: Vec::new(),
        }
    }

    #[cfg(test)]
    fn with_test_environment(
        mut self,
        key: impl Into<OsString>,
        value: impl Into<OsString>,
    ) -> Self {
        self.test_environment.push((key.into(), value.into()));
        self
    }

    pub fn list(&self) -> Result<Vec<WatchedSender>, EngineError> {
        self.request::<SenderItems>("watchlist.list", json!({}))
            .map(|data| data.items)
    }

    pub fn query_inbox(&self, query: InboxQuery) -> Result<InboxPage, EngineError> {
        let page: InboxPage = self.request(
            "inbox.query",
            json!({
                "limit": query.limit,
                "cursor": query.cursor,
                "provider": query.provider,
                "account_id": query.account_id,
                "sender": query.sender,
                "sender_query": query.sender_query,
                "priority": query.priority,
                "category": query.category,
                "status": query.status,
                "keyword": query.keyword,
            }),
        )?;
        if page.items.iter().any(|item| !item.has_own_origin()) {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid Inbox origin",
            ));
        }
        Ok(page)
    }

    pub fn connect_catalog(&self) -> Result<ConnectCapabilities, EngineError> {
        self.request("connect.catalog", json!({}))
    }

    pub fn list_automation_rules(&self) -> Result<AutomationRules, EngineError> {
        self.request("automation.rules.list", json!({}))
    }

    pub fn get_automation_rule(
        &self,
        rule_id: String,
    ) -> Result<AutomationRuleResult, EngineError> {
        self.request("automation.rules.get", json!({"rule_id": rule_id}))
    }

    pub fn prepare_automation_rule(
        &self,
        definition: Value,
    ) -> Result<PreparedAutomationRule, EngineError> {
        self.request(
            "automation.rules.prepare",
            json!({"definition": definition}),
        )
    }

    pub fn put_automation_rule(
        &self,
        definition: Value,
        rule_id: Option<String>,
        expected_version: Option<i64>,
    ) -> Result<AutomationRuleResult, EngineError> {
        let payload = match (rule_id, expected_version) {
            (None, None) => json!({"definition": definition}),
            (Some(rule_id), Some(expected_version)) => {
                json!({"definition": definition, "rule_id": rule_id, "expected_version": expected_version})
            }
            _ => {
                return Err(EngineError::host(
                    "invalid_request",
                    "Rule identity and version must be supplied together",
                ));
            }
        };
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request("automation.rules.put_watched", payload)
    }

    pub fn set_automation_rule_enabled(
        &self,
        rule_id: String,
        expected_version: i64,
        enabled: bool,
    ) -> Result<AutomationRuleResult, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request(
            "automation.rules.set_enabled",
            json!({"rule_id": rule_id, "expected_version": expected_version, "enabled": enabled}),
        )
    }

    pub fn delete_automation_rule(
        &self,
        rule_id: String,
        expected_version: i64,
    ) -> Result<AutomationRuleDeleted, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request(
            "automation.rules.delete",
            json!({"rule_id": rule_id, "expected_version": expected_version}),
        )
    }

    pub fn list_certificate_expiry_ledger(
        &self,
        today: String,
        limit: u32,
    ) -> Result<CertificateExpiryLedger, EngineError> {
        self.request(
            "certificate.expiry_ledger.list",
            json!({"today": today, "limit": limit}),
        )
    }

    pub fn prepare_inbox_removal(
        &self,
        kind: String,
        message_id: Option<String>,
    ) -> Result<InboxRemovalPrepared, EngineError> {
        self.request(
            "inbox.removal.prepare",
            inbox_removal_payload(Some(kind), message_id),
        )
    }

    pub(crate) fn prepare_saved_inbox_removal(
        &self,
        kind: String,
        message_id: Option<String>,
    ) -> Result<InboxRemovalPrepared, EngineError> {
        let location = self.request::<OperationLockLocation>("host.operation_lock", json!({}))?;
        let prepared = self.prepare_inbox_removal(kind.clone(), message_id.clone())?;
        crate::inbox_removal::remember(
            &location.path,
            crate::inbox_removal::SavedRemoval {
                request_id: prepared.request_id.clone(),
                kind,
                message_id,
            },
        )
        .map_err(|_| EngineError::host("host_error", "Local removal recovery is unavailable"))?;
        Ok(prepared)
    }

    pub fn inbox_removal_status(
        &self,
        request_id: String,
        kind: Option<String>,
        message_id: Option<String>,
    ) -> Result<InboxRemovalResult, EngineError> {
        let mut payload = inbox_removal_payload(kind, message_id);
        payload["request_id"] = json!(request_id);
        self.request("inbox.removal.status", payload)
    }

    pub(crate) fn saved_inbox_removals(
        &self,
    ) -> Result<Vec<crate::inbox_removal::SavedRemoval>, EngineError> {
        let location = self.request::<OperationLockLocation>("host.operation_lock", json!({}))?;
        crate::inbox_removal::read(&location.path)
            .map_err(|_| EngineError::host("host_error", "Local removal recovery is unavailable"))
    }

    pub(crate) fn acknowledge_rendered_inbox_removal(
        &self,
        request_id: String,
    ) -> Result<(), EngineError> {
        self.reconcile_inbox_removal_status(request_id, None, None, true)
            .map(|_| ())
    }

    pub(crate) fn recover_inbox_removal_status(
        &self,
        request_id: String,
        kind: Option<String>,
        message_id: Option<String>,
    ) -> Result<InboxRemovalResult, EngineError> {
        self.reconcile_inbox_removal_status(request_id, kind, message_id, false)
    }

    fn reconcile_inbox_removal_status(
        &self,
        request_id: String,
        kind: Option<String>,
        message_id: Option<String>,
        rendered: bool,
    ) -> Result<InboxRemovalResult, EngineError> {
        self.with_operation_lock_location(|path| {
            let saved = crate::inbox_removal::read(path).map_err(|_| {
                EngineError::host("host_error", "Local removal recovery is unavailable")
            })?;
            let entry = saved
                .into_iter()
                .find(|saved| saved.request_id == request_id);
            let (kind, message_id) = entry.map_or((kind, message_id), |saved| {
                (Some(saved.kind), saved.message_id)
            });
            let result = self.inbox_removal_status(request_id.clone(), kind, message_id);
            let discard = match &result {
                Ok(receipt) => rendered && receipt.outcome == InboxRemovalOutcome::Completed,
                // request() records the diagnostic. Invalid is never evidence
                // that the request did not commit; preserve its original error.
                Err(error) => matches!(error.code.as_str(), "not_found" | "invalid_request"),
            };
            if discard {
                crate::inbox_removal::forget(path, &request_id).map_err(|_| {
                    EngineError::host("host_error", "Local removal recovery is unavailable")
                })?;
            }
            result
        })
    }

    pub fn delete_inbox_item(
        &self,
        message_id: String,
        request_id: String,
    ) -> Result<InboxDeletion, EngineError> {
        let response = self.request::<InboxDeletion>(
            "inbox.delete",
            json!({"message_id": message_id.clone(), "request_id": request_id}),
        )?;
        if response.message_id == message_id {
            return Ok(response);
        }
        Err(EngineError::host(
            "engine_protocol_error",
            "Watcher engine returned an invalid inbox deletion result",
        ))
    }

    pub fn clear_inbox(&self, request_id: String) -> Result<InboxClear, EngineError> {
        self.request::<InboxClear>("inbox.clear", json!({"request_id": request_id}))
    }

    fn require_saved_inbox_removal(&self, request_id: &str) -> Result<(), EngineError> {
        let location = self.request::<OperationLockLocation>("host.operation_lock", json!({}))?;
        let requests = crate::inbox_removal::read(&location.path).map_err(|_| {
            EngineError::host("host_error", "Local removal recovery is unavailable")
        })?;
        if requests
            .iter()
            .any(|request| request.request_id == request_id)
        {
            Ok(())
        } else {
            Err(EngineError::host(
                "invalid_request",
                "Local removal request is no longer saved",
            ))
        }
    }

    pub(crate) fn delete_saved_inbox_item(
        &self,
        message_id: String,
        request_id: String,
    ) -> Result<InboxDeletion, EngineError> {
        self.require_saved_inbox_removal(&request_id)?;
        self.delete_inbox_item(message_id, request_id)
    }

    pub(crate) fn clear_saved_inbox(&self, request_id: String) -> Result<InboxClear, EngineError> {
        self.require_saved_inbox_removal(&request_id)?;
        self.clear_inbox(request_id)
    }

    pub fn requeue_analysis(&self, message_id: String) -> Result<(), EngineError> {
        let response =
            self.request::<AnalysisRequeue>("analysis.requeue", json!({"message_id": message_id}))?;
        if response.status == "requeued" {
            return Ok(());
        }
        Err(EngineError::host(
            "engine_protocol_error",
            "Watcher engine returned an invalid analysis requeue result",
        ))
    }

    pub fn export_attachment(
        &self,
        message_id: String,
        part_id: String,
        destination_dir: PathBuf,
    ) -> Result<ExportedAttachment, EngineError> {
        self.request(
            "attachment.export",
            json!({
                "destination_dir": destination_dir,
                "message_id": message_id,
                "part_id": part_id,
            }),
        )
    }

    pub fn attachment_capabilities(
        &self,
        message_id: String,
        part_id: String,
    ) -> Result<ConnectCapabilities, EngineError> {
        self.request(
            "connect.attachment.capabilities",
            json!({"message_id": message_id, "part_id": part_id}),
        )
    }

    // These fields mirror the explicit, versioned engine request instead of hiding
    // provider or effect-confirmation identity in a loosely typed object.
    #[allow(clippy::too_many_arguments)]
    pub fn invoke_attachment_capability(
        &self,
        request_id: String,
        message_id: String,
        part_id: String,
        provider: ConnectProviderIdentity,
        capability: ConnectCapabilityRef,
        parameters: BTreeMap<String, Value>,
        confirmed: bool,
    ) -> Result<ConnectInvocationResult, EngineError> {
        self.request(
            "connect.attachment.invoke",
            json!({
                "request_id": request_id,
                "message_id": message_id,
                "part_id": part_id,
                "provider": provider,
                "capability": capability,
                "parameters": parameters,
                "confirmed": confirmed,
            }),
        )
    }

    pub fn pump_connect_queue(&self) -> Result<ConnectQueuePump, EngineError> {
        self.request("connect.queue.pump", json!({"limit": 25}))
    }

    pub fn present_capability_output(
        &self,
        message_id: String,
        part_id: String,
        job_id: String,
        artifact_id: String,
    ) -> Result<ConnectOutputView, EngineError> {
        self.request(
            "connect.output.present",
            json!({
                "message_id": message_id,
                "part_id": part_id,
                "job_id": job_id,
                "artifact_id": artifact_id,
            }),
        )
    }

    pub fn export_capability_output(
        &self,
        message_id: String,
        part_id: String,
        job_id: String,
        artifact_id: String,
        destination_dir: PathBuf,
    ) -> Result<ExportedCapabilityOutput, EngineError> {
        self.request(
            "connect.output.export",
            json!({
                "message_id": message_id,
                "part_id": part_id,
                "job_id": job_id,
                "artifact_id": artifact_id,
                "destination_dir": destination_dir,
            }),
        )
    }

    pub fn health(&self) -> Result<HealthStatus, EngineError> {
        self.request("health.get", json!({}))
    }

    pub fn connect_entitlement_status(&self) -> Result<ConnectEntitlementStatus, EngineError> {
        self.request("connect.entitlement.status", json!({}))
    }

    pub fn install_connect_entitlement(
        &self,
        source_path: PathBuf,
    ) -> Result<ConnectEntitlementStatus, EngineError> {
        self.request(
            "connect.entitlement.install",
            json!({"source_path": source_path}),
        )
    }

    fn lock_mailbox_operation(
        &self,
    ) -> Result<std::sync::MutexGuard<'_, MailboxOperationState>, EngineError> {
        self.mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))
    }

    fn complete_mailbox_mutation<T>(
        &self,
        operation: impl FnOnce() -> Result<T, EngineError>,
        stamp_revision: impl FnOnce(&mut T, u64),
    ) -> Result<T, EngineError> {
        let mut state = self.lock_mailbox_operation()?;
        let next_revision = state.revision.checked_add(1).ok_or_else(|| {
            EngineError::host(
                "host_error",
                "Email account operation revision is exhausted",
            )
        })?;
        state.revision = next_revision;
        match operation() {
            Ok(mut result) => {
                stamp_revision(&mut result, next_revision);
                Ok(result)
            }
            Err(mut error) => {
                error.mailbox_operation_revision = Some(next_revision);
                Err(error)
            }
        }
    }

    pub fn authorize_gmail(&self) -> Result<GmailAuthorization, EngineError> {
        self.complete_mailbox_mutation(
            || self.request("gmail.authorize", json!({})),
            |result: &mut GmailAuthorization, revision| {
                result.mailbox_operation_revision = revision;
            },
        )
    }

    pub fn mail_accounts(&self) -> Result<MailAccounts, EngineError> {
        let state = self.lock_mailbox_operation()?;
        let mut result: MailAccounts = self.request("mail.accounts.list", json!({}))?;
        result.mailbox_operation_revision = state.revision;
        Ok(result)
    }

    pub fn gmail_label_catalog(
        &self,
        provider: String,
        account_id: String,
    ) -> Result<GmailLabelCatalog, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        let result: GmailLabelCatalog = self.request(
            "gmail.labels.catalog",
            json!({"provider": provider, "account_id": account_id}),
        )?;
        if result.provider != provider || result.account_id != account_id {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned a mismatched Gmail label catalog",
            ));
        }
        Ok(result)
    }

    pub fn gmail_label_selectors(
        &self,
        provider: String,
        account_id: String,
    ) -> Result<GmailLabelSelectors, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        let result: GmailLabelSelectors = self.request(
            "gmail.label_selectors.list",
            json!({"provider": provider, "account_id": account_id}),
        )?;
        if result.provider != provider || result.account_id != account_id {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned mismatched Gmail label selectors",
            ));
        }
        Ok(result)
    }

    pub fn add_gmail_label_selector(
        &self,
        provider: String,
        account_id: String,
        label_id: String,
        expected_revision: u64,
    ) -> Result<GmailLabelSelectorAdded, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        let result: GmailLabelSelectorAdded = self.request(
            "gmail.label_selectors.add",
            json!({
                "provider": provider,
                "account_id": account_id,
                "label_id": label_id,
                "expected_revision": expected_revision,
            }),
        )?;
        if result.item.label_id != label_id {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned a mismatched Gmail label selector",
            ));
        }
        Ok(result)
    }

    pub fn remove_gmail_label_selector(
        &self,
        provider: String,
        account_id: String,
        selector_id: String,
        expected_revision: u64,
    ) -> Result<GmailLabelSelectorRemoved, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        let result: GmailLabelSelectorRemoved = self.request(
            "gmail.label_selectors.remove",
            json!({
                "provider": provider,
                "account_id": account_id,
                "selector_id": selector_id,
                "expected_revision": expected_revision,
            }),
        )?;
        if result.removed_selector_id != selector_id {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned a mismatched removed Gmail label selector",
            ));
        }
        Ok(result)
    }

    fn calendar_consent_request(
        &self,
        action: &str,
        profile: CalendarConsentProfile,
        provider: String,
        account_id: String,
    ) -> Result<CalendarConsentStatus, EngineError> {
        let operation = format!("calendar.{}.{}", profile.as_str(), action);
        let status: CalendarConsentStatus = self.request(
            &operation,
            json!({"provider": provider, "account_id": account_id}),
        )?;
        if status.account_id != account_id
            || status.profile != profile
            || status.scope != profile.expected_scope()
        {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned a mismatched calendar consent status",
            ));
        }
        Ok(status)
    }

    pub fn calendar_consent_status(
        &self,
        profile: CalendarConsentProfile,
        provider: String,
        account_id: String,
    ) -> Result<CalendarConsentStatus, EngineError> {
        self.calendar_consent_request("status", profile, provider, account_id)
    }

    pub fn connect_calendar_consent(
        &self,
        profile: CalendarConsentProfile,
        provider: String,
        account_id: String,
    ) -> Result<CalendarConsentStatus, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.calendar_consent_request("connect", profile, provider, account_id)
    }

    pub fn disconnect_calendar_consent(
        &self,
        profile: CalendarConsentProfile,
        provider: String,
        account_id: String,
    ) -> Result<CalendarConsentStatus, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.calendar_consent_request("disconnect", profile, provider, account_id)
    }

    #[allow(clippy::too_many_arguments)]
    pub fn decide_calendar_proposal(
        &self,
        message_id: String,
        run_id: String,
        state_version: i64,
        proposal_version: i64,
        proposal_sha256: String,
        decision: String,
    ) -> Result<CalendarDecisionResult, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request(
            "calendar.automation.decide",
            json!({
                "decision": decision,
                "message_id": message_id,
                "proposal_sha256": proposal_sha256,
                "proposal_version": proposal_version,
                "run_id": run_id,
                "state_version": state_version,
            }),
        )
    }

    pub fn decide_automation_fire(
        &self,
        fire_id: String,
        expected_version: i64,
        prepared_identity_sha256: String,
        decision: String,
    ) -> Result<AutomationDecisionResult, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request(
            "automation.fire.decide",
            json!({
                "fire_id": fire_id,
                "expected_version": expected_version,
                "prepared_identity_sha256": prepared_identity_sha256,
                "decision": decision,
            }),
        )
    }

    pub fn connect_mail_provider(
        &self,
        provider: String,
        connection: Option<MailServerConnection>,
    ) -> Result<MailAccountResult, EngineError> {
        let payload = match connection {
            Some(connection) => json!({"provider": provider, "connection": connection}),
            None => json!({"provider": provider}),
        };
        self.complete_mailbox_mutation(
            || self.request("mail.accounts.connect", payload),
            |result: &mut MailAccountResult, revision| {
                result.mailbox_operation_revision = revision;
            },
        )
    }

    pub fn reconnect_mail_account(
        &self,
        provider: String,
        account_id: String,
        connection: Option<MailServerConnection>,
    ) -> Result<MailAccountResult, EngineError> {
        let payload = match connection {
            Some(connection) => json!({
                "provider": provider,
                "account_id": account_id,
                "connection": connection,
            }),
            None => json!({"provider": provider, "account_id": account_id}),
        };
        self.complete_mailbox_mutation(
            || self.request("mail.accounts.reconnect", payload),
            |result: &mut MailAccountResult, revision| {
                result.mailbox_operation_revision = revision;
            },
        )
    }

    pub fn disconnect_mail_account(
        &self,
        provider: String,
        account_id: String,
    ) -> Result<MailAccountResult, EngineError> {
        self.complete_mailbox_mutation(
            || {
                self.request(
                    "mail.accounts.disconnect",
                    json!({"provider": provider, "account_id": account_id}),
                )
            },
            |result: &mut MailAccountResult, revision| {
                result.mailbox_operation_revision = revision;
            },
        )
    }

    pub fn activate_mail_account(
        &self,
        provider: String,
        account_id: String,
    ) -> Result<MailAccountResult, EngineError> {
        self.complete_mailbox_mutation(
            || {
                self.request(
                    "mail.accounts.activate",
                    json!({"provider": provider, "account_id": account_id}),
                )
            },
            |result: &mut MailAccountResult, revision| {
                result.mailbox_operation_revision = revision;
            },
        )
    }

    #[cfg(test)]
    pub fn settings_with_timeout(&self, timeout: Duration) -> Result<EngineSettings, EngineError> {
        self.request_with_timeout("settings.get", json!({}), timeout)
    }

    pub fn settings(&self) -> Result<EngineSettings, EngineError> {
        self.request("settings.get", json!({}))
    }

    pub fn admission_snapshot(&self) -> Result<AdmissionSnapshot, EngineError> {
        let snapshot: AdmissionSnapshot = self.request_with_timeout(
            "config.admission.snapshot",
            json!({}),
            DISCLOSURE_REQUEST_TIMEOUT,
        )?;
        if snapshot.token.is_valid() {
            Ok(snapshot)
        } else {
            Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid configuration admission token",
            ))
        }
    }

    pub fn compare_admission(&self, token: &AdmissionToken) -> Result<(), EngineError> {
        if !token.is_valid() {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Desktop configuration admission token is invalid",
            ));
        }
        let comparison: AdmissionComparison = self.request_with_timeout(
            "config.admission.compare",
            json!({"token": token}),
            DISCLOSURE_REQUEST_TIMEOUT,
        )?;
        if comparison.current {
            Ok(())
        } else {
            Err(EngineError::host(
                "configuration_admission_changed",
                "Watcher configuration changed during admission",
            ))
        }
    }

    pub(crate) fn install_admission_binding(
        &self,
        lease: AdmissionLease,
        token: AdmissionToken,
        observer: AdmissionErrorObserver,
    ) {
        *self
            .admission_binding
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner) = Some(AdmissionBinding {
            lease,
            token,
            observer,
        });
    }

    pub(crate) fn clear_admission_binding(&self, lease: &AdmissionLease) {
        let mut installed = self
            .admission_binding
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        if installed
            .as_ref()
            .is_some_and(|binding| binding.lease.is_same(lease))
        {
            *installed = None;
        }
    }

    pub fn ntfy_disclosure_status(&self) -> Result<NtfyDisclosureStatus, EngineError> {
        self.request_with_timeout(
            "config.ntfy_disclosure.status",
            json!({}),
            DISCLOSURE_REQUEST_TIMEOUT,
        )
    }

    pub fn acknowledge_ntfy_disclosure(
        &self,
        expected_revision: String,
    ) -> Result<(), EngineError> {
        let response: NtfyDisclosureAcknowledgement = self.request_with_timeout(
            "config.ntfy_disclosure.acknowledge",
            json!({"expected_revision": expected_revision}),
            DISCLOSURE_REQUEST_TIMEOUT,
        )?;
        if response.acknowledged {
            Ok(())
        } else {
            Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid disclosure acknowledgement",
            ))
        }
    }

    #[cfg(test)]
    pub fn config_present(&self) -> Result<bool, EngineError> {
        match std::fs::symlink_metadata(&self.config_path) {
            Ok(_) => Ok(true),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
            Err(_) => Err(EngineError::host(
                "host_error",
                "Desktop could not inspect watcher configuration",
            )),
        }
    }

    pub fn initialize_config(
        &self,
        timezone: String,
        model_base_url: String,
        model_name: String,
        desktop_initialization_receipt: String,
    ) -> Result<ConfigInitialization, EngineError> {
        self.request_inner(
            "config.initialize",
            json!({
                "desktop_initialization_receipt": desktop_initialization_receipt,
                "model_base_url": model_base_url,
                "model_name": model_name,
                "timezone": timezone,
            }),
            Some(self.config_initialization_timeout()),
            EngineRequestCommitRisk::ConfigInitialization,
        )
    }

    fn config_initialization_timeout(&self) -> Duration {
        self.request_timeout
            .unwrap_or(CONFIG_INITIALIZATION_REQUEST_TIMEOUT)
    }

    pub fn update_settings(
        &self,
        poll_interval_minutes: u64,
        retention_days: u64,
        notifications_enabled: bool,
        model_base_url: Option<String>,
        model_name: Option<String>,
    ) -> Result<EngineSettings, EngineError> {
        let mut payload = json!({
            "notifications_enabled": notifications_enabled,
            "poll_interval_minutes": poll_interval_minutes,
            "retention_days": retention_days,
        });
        if let Some(value) = model_base_url {
            payload["model_base_url"] = Value::String(value);
        }
        if let Some(value) = model_name {
            payload["model_name"] = Value::String(value);
        }
        self.request("settings.update", payload)
    }

    pub fn with_request_timeout(&self, timeout: Duration) -> Self {
        let mut engine = self.clone();
        engine.request_timeout = Some(timeout);
        engine
    }

    pub(crate) fn with_operation_deadline(&self, deadline: Instant) -> Self {
        let mut engine = self.clone();
        engine.operation_deadline = Some(
            self.operation_deadline
                .map_or(deadline, |old| old.min(deadline)),
        );
        engine
    }

    pub(crate) fn with_cancellation(&self, cancellation: CancellationToken) -> Self {
        let mut engine = self.clone();
        engine.cancellations.push(cancellation);
        engine
    }

    fn check_cancellation(&self) -> Result<(), EngineError> {
        if cancellation_requested(&self.cancellations) {
            Err(engine_cancelled())
        } else {
            Ok(())
        }
    }

    fn request_deadline(&self, timeout: Option<Duration>, started: Instant) -> Option<Instant> {
        let request = timeout.and_then(|timeout| started.checked_add(timeout));
        match (request, self.operation_deadline) {
            (Some(request), Some(operation)) => Some(request.min(operation)),
            (request, operation) => request.or(operation),
        }
    }

    fn remaining_request_time(deadline: Option<Instant>) -> Result<Option<Duration>, EngineError> {
        deadline
            .map(|deadline| {
                deadline
                    .checked_duration_since(Instant::now())
                    .filter(|remaining| !remaining.is_zero())
                    .ok_or_else(|| {
                        EngineError::host(
                            "engine_timeout",
                            "Watcher engine did not respond before its timeout",
                        )
                    })
            })
            .transpose()
    }

    fn mailbox_operation_lock(
        &self,
    ) -> Result<(MutexGuard<'_, MailboxOperationState>, Option<Duration>), EngineError> {
        let deadline = self.request_deadline(self.request_timeout, Instant::now());
        if deadline.is_none() && self.cancellations.is_empty() {
            return self
                .mailbox_operation_gate
                .lock()
                .map(|guard| (guard, None))
                .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"));
        }
        loop {
            self.check_cancellation()?;
            Self::remaining_request_time(deadline)?;
            match self.mailbox_operation_gate.try_lock() {
                Ok(guard) => {
                    self.check_cancellation()?;
                    return Ok((guard, Self::remaining_request_time(deadline)?));
                }
                Err(MutexTryLockError::Poisoned(_)) => {
                    return Err(EngineError::host(
                        "host_error",
                        "Email account coordinator stopped",
                    ));
                }
                Err(MutexTryLockError::WouldBlock) => {
                    std::thread::sleep(
                        Self::remaining_request_time(deadline)?
                            .unwrap_or(ENGINE_LOCK_RETRY)
                            .min(ENGINE_LOCK_RETRY),
                    );
                }
            }
        }
    }

    #[cfg(test)]
    pub fn check(&self) -> Result<CheckResult, EngineError> {
        self.check_with_mailbox_revision()
            .map(|result| result.check)
    }

    pub(crate) fn check_with_mailbox_revision(&self) -> Result<MailboxCheckResult, EngineError> {
        let (state, remaining) = self.mailbox_operation_lock()?;
        let mailbox_operation_revision = state.revision;
        self.request_inner(
            "watcher.check",
            json!({"dry_run": false}),
            remaining,
            EngineRequestCommitRisk::None,
        )
        .map(|check| MailboxCheckResult {
            check,
            mailbox_operation_revision,
        })
        .map_err(|mut error| {
            error.mailbox_operation_revision = Some(mailbox_operation_revision);
            error
        })
    }

    pub(crate) fn run_with_operation_lock<T>(
        &self,
        operation: impl FnOnce() -> Result<T, EngineError>,
    ) -> Result<T, EngineError> {
        self.with_operation_lock_location(|_| operation())
    }

    fn with_operation_lock_location<T>(
        &self,
        operation: impl FnOnce(&Path) -> Result<T, EngineError>,
    ) -> Result<T, EngineError> {
        let location = self.request::<OperationLockLocation>("host.operation_lock", json!({}))?;
        let _lock = HostOperationLock::acquire(&location.path)?;
        Self::remaining_request_time(self.operation_deadline)?;
        operation(&location.path)
    }

    #[cfg(test)]
    pub fn pending_notifications(
        &self,
        limit: u16,
    ) -> Result<Vec<NotificationIntent>, EngineError> {
        self.request::<NotificationItems>("notifications.pending", json!({"limit": limit}))
            .map(|data| data.items)
    }

    pub(crate) fn pending_notifications_under_host_lock(
        &self,
        limit: u16,
    ) -> Result<Vec<NotificationIntent>, EngineError> {
        self.request::<NotificationItems>(
            "notifications.pending_under_host_lock",
            json!({"limit": limit}),
        )
        .map(|data| data.items)
    }

    pub(crate) fn pending_notification_count_under_host_lock(&self) -> Result<u64, EngineError> {
        self.request::<NotificationCount>("notifications.count_under_host_lock", json!({}))
            .map(|data| data.count)
    }

    pub fn acknowledge_notification(&self, intent: &NotificationIntent) -> Result<(), EngineError> {
        let acknowledgement = self.request::<NotificationAcknowledgement>(
            "notifications.ack",
            json!({
                "analysis_at": &intent.analysis_at,
                "kind": &intent.kind,
                "message_id": &intent.message_id,
                "revision": &intent.revision,
                "subject_id": &intent.subject_id,
                "subject_type": &intent.subject_type,
            }),
        )?;
        if matches!(
            acknowledgement.status.as_str(),
            "acknowledged" | "already_acknowledged"
        ) {
            return Ok(());
        }
        Err(EngineError::host(
            "engine_protocol_error",
            "Watcher engine returned an invalid notification acknowledgement",
        ))
    }

    pub fn add(&self, email: String, name: Option<String>) -> Result<WatchedSender, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request::<SenderItem>("watchlist.add", json!({"email": email, "name": name}))
            .map(|data| data.item)
    }

    pub fn remove(&self, email: String) -> Result<WatchedSender, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        self.request::<SenderItem>("watchlist.remove", json!({"email": email}))
            .map(|data| data.item)
    }

    pub fn list_vendors(&self) -> Result<Vec<Vendor>, EngineError> {
        self.request::<VendorItems>("vendors.list", json!({}))
            .map(|data| data.items)
    }

    pub fn list_threads(&self, query: ThreadListQuery) -> Result<ThreadPage, EngineError> {
        self.request("threads.list", json!(query))
    }

    pub fn resolve_thread(
        &self,
        query: ThreadResolveQuery,
    ) -> Result<ThreadResolveResult, EngineError> {
        let response: ThreadResolveResult = self.request("threads.resolve", json!(query))?;
        if !response.valid_for(&query) {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid thread resolution",
            ));
        }
        Ok(response)
    }

    pub fn thread_messages(
        &self,
        query: ThreadMessagesQuery,
    ) -> Result<ThreadMessagePage, EngineError> {
        let action_selection = query.action_selection()?;
        let page: ThreadMessagePage = self.request("threads.messages", json!(query))?;
        if !page.thread.valid_for(&query) || page.items.iter().any(|item| !item.body_state.valid())
        {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned invalid body metadata",
            ));
        }
        if !page.has_valid_action_records(action_selection) {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned invalid Inbox action records",
            ));
        }
        Ok(page)
    }

    pub fn thread_body(&self, query: ThreadBodyQuery) -> Result<ThreadBodyResponse, EngineError> {
        let response: ThreadBodyResponse = self.request("threads.body", json!(query))?;
        if !response.body.valid() {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid body",
            ));
        }
        Ok(response)
    }

    pub fn thread_copies(
        &self,
        query: ThreadCopiesQuery,
    ) -> Result<ThreadCopiesResult, EngineError> {
        if query.inventory() {
            self.request("threads.copies", json!(query))
                .map(ThreadCopiesResult::Inventory)
        } else {
            self.request("threads.copies", json!(query))
                .map(ThreadCopiesResult::Copies)
        }
    }

    pub fn create_vendor(&self, display_name: String) -> Result<Vendor, EngineError> {
        self.vendor_mutation(
            "vendors.create",
            None,
            json!({"display_name": display_name}),
        )
    }

    pub fn rename_vendor(
        &self,
        vendor_id: String,
        display_name: String,
    ) -> Result<Vendor, EngineError> {
        self.vendor_mutation(
            "vendors.rename",
            Some(&vendor_id),
            json!({"vendor_id": vendor_id, "display_name": display_name}),
        )
    }

    pub fn add_vendor_address(
        &self,
        vendor_id: String,
        address: String,
    ) -> Result<Vendor, EngineError> {
        self.vendor_mutation(
            "vendors.addresses.add",
            Some(&vendor_id),
            json!({"vendor_id": vendor_id, "address": address}),
        )
    }

    pub fn remove_vendor_address(
        &self,
        vendor_id: String,
        address: String,
        unwatch: bool,
    ) -> Result<Vendor, EngineError> {
        self.vendor_mutation(
            "vendors.addresses.remove",
            Some(&vendor_id),
            json!({"vendor_id": vendor_id, "address": address, "unwatch": unwatch}),
        )
    }

    pub fn delete_vendor(
        &self,
        vendor_id: String,
        unwatch_addresses: bool,
    ) -> Result<VendorDeleted, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        let result: VendorDeleted = self.request(
            "vendors.delete",
            json!({"vendor_id": vendor_id, "unwatch_addresses": unwatch_addresses}),
        )?;
        if !result.deleted || result.vendor_id != vendor_id {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid vendor deletion",
            ));
        }
        Ok(result)
    }

    // Vendor mutations can change the watchlist, so they serialize with
    // mailbox operations like watchlist.add and watchlist.remove.
    fn vendor_mutation(
        &self,
        operation: &str,
        vendor_id: Option<&str>,
        payload: Value,
    ) -> Result<Vendor, EngineError> {
        let _guard = self
            .mailbox_operation_gate
            .lock()
            .map_err(|_| EngineError::host("host_error", "Email account coordinator stopped"))?;
        let result = self.request::<VendorItem>(operation, payload)?;
        let mut item = result.item;
        item.notice = result.notice;
        if vendor_id.is_some_and(|expected| item.vendor_id != expected) {
            return Err(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned a different vendor",
            ));
        }
        Ok(item)
    }

    fn request<T: DeserializeOwned>(
        &self,
        operation: &str,
        payload: Value,
    ) -> Result<T, EngineError> {
        self.request_inner(
            operation,
            payload,
            self.request_timeout,
            EngineRequestCommitRisk::None,
        )
    }

    fn request_with_timeout<T: DeserializeOwned>(
        &self,
        operation: &str,
        payload: Value,
        timeout: Duration,
    ) -> Result<T, EngineError> {
        self.request_inner(
            operation,
            payload,
            Some(timeout),
            EngineRequestCommitRisk::None,
        )
    }

    fn request_inner<T: DeserializeOwned>(
        &self,
        operation: &str,
        payload: Value,
        timeout: Option<Duration>,
        commit_risk: EngineRequestCommitRisk,
    ) -> Result<T, EngineError> {
        #[cfg(windows)]
        let proof_operation = match operation {
            "config.ntfy_disclosure.status"
            | "config.admission.snapshot"
            | "config.admission.compare"
            | "host.operation_lock"
            | "connect.queue.pump"
            | "notifications.pending_under_host_lock"
            | "notifications.count_under_host_lock"
            | "mail.accounts.list"
            | "watchlist.list"
            | "inbox.conversations.query"
            | "health.get"
            | "watcher.check" => operation,
            _ => "unlabelled",
        };
        #[cfg(windows)]
        let proof_request = {
            use std::sync::atomic::{AtomicU64, Ordering};

            static NEXT_REQUEST: AtomicU64 = AtomicU64::new(1);
            std::env::var_os("EOM_EMAIL_WATCHER_PROOF_ADMISSION_TRACE")
                .is_some()
                .then(|| NEXT_REQUEST.fetch_add(1, Ordering::Relaxed))
        };
        #[cfg(windows)]
        let mark = |phase, pid, budget_ns| {
            if let Some(request) = proof_request {
                startup_proof_mark(request, proof_operation, phase, pid, budget_ns);
            }
        };
        self.check_cancellation()?;
        Self::remaining_request_time(self.operation_deadline)?;
        let admission_binding = if operation_requires_admission_token(operation) {
            self.admission_binding
                .lock()
                .map_err(|_| {
                    EngineError::host("host_error", "Configuration admission coordinator stopped")
                })?
                .clone()
        } else {
            None
        };
        let request = EngineRequest {
            protocol: PROTOCOL_VERSION,
            operation,
            config_path: self.config_path.to_string_lossy().into_owned(),
            payload,
            admission_token: admission_binding
                .as_ref()
                .map(|binding| binding.token.clone()),
        };
        let encoded = serde_json::to_vec(&request).map_err(|_| {
            EngineError::host(
                "host_error",
                "Desktop host could not encode the engine request",
            )
        })?;

        let mut command = Command::new(&self.program);
        command
            .args(&self.args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        #[cfg(test)]
        command.envs(self.test_environment.iter().cloned());
        #[cfg(unix)]
        command.process_group(0);
        #[cfg(windows)]
        mark("before_spawn", 0, None);
        let child = EngineChild::spawn(&mut command, &self.cancellations).map_err(|_| {
            EngineError::host(
                "engine_unavailable",
                "Watcher engine is unavailable; reinstall it or inspect desktop logs",
            )
        })?;
        #[cfg(windows)]
        let proof_pid = if proof_request.is_some() {
            child
                .control
                .with_process(|process| Ok(process.process.id()))
                .unwrap_or(0)
        } else {
            0
        };
        #[cfg(windows)]
        mark("spawned", proof_pid, None);

        let write_result = child
            .take_stdin()
            .map_err(|_| EngineError::host("host_error", "Engine stdin was unavailable"))?
            .ok_or_else(|| EngineError::host("host_error", "Engine stdin was unavailable"))
            .and_then(|mut stdin| {
                stdin.write_all(&encoded).map_err(|_| {
                    EngineError::host(
                        "engine_unavailable",
                        "Watcher engine stopped before startup",
                    )
                })
            });
        if let Err(error) = write_result {
            child.terminate();
            return Err(error);
        }

        let started = Instant::now();
        let deadline = self.request_deadline(timeout, started);
        #[cfg(windows)]
        mark(
            "stdin_dispatched",
            proof_pid,
            deadline
                .and_then(|deadline| deadline.checked_duration_since(started))
                .map(|duration| duration.as_nanos()),
        );
        let status = loop {
            if cancellation_requested(&self.cancellations) {
                child.terminate();
                return Err(commit_risk.map_post_dispatch(engine_cancelled()));
            }
            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) => {
                    if deadline.is_some_and(|deadline| Instant::now() >= deadline) {
                        #[cfg(windows)]
                        mark("child_wait_timeout", proof_pid, None);
                        child.terminate();
                        return Err(commit_risk.map_post_dispatch(EngineError::host(
                            "engine_timeout",
                            "Watcher engine did not respond before its timeout",
                        )));
                    }
                    std::thread::sleep(ENGINE_PIPE_POLL);
                }
                Err(_) => {
                    child.terminate();
                    return Err(commit_risk.map_post_dispatch(EngineError::host(
                        "engine_unavailable",
                        "Watcher engine status could not be inspected",
                    )));
                }
            }
        };

        let output = child
            .collect_output(status, &self.cancellations, deadline)
            .map_err(|error| {
                let error = match error {
                    EngineOutputError::Cancelled => engine_cancelled(),
                    EngineOutputError::TimedOut => {
                        #[cfg(windows)]
                        mark("collection_timeout", proof_pid, None);
                        EngineError::host(
                            "engine_timeout",
                            "Watcher engine did not respond before its timeout",
                        )
                    }
                    EngineOutputError::StdoutTooLarge | EngineOutputError::StderrTooLarge => {
                        EngineError::host(
                            "engine_protocol_error",
                            "Watcher engine returned an invalid response; inspect desktop logs",
                        )
                    }
                    EngineOutputError::Io => EngineError::host(
                        "engine_unavailable",
                        "Watcher engine did not return a result",
                    ),
                };
                commit_risk.map_post_dispatch(error)
            })?;
        let stderr = String::from_utf8_lossy(&output.stderr);
        if !stderr.trim().is_empty() {
            eprintln!("watcher engine {operation} stderr: {}", stderr.trim());
        }
        let envelope: EngineEnvelope<T> = serde_json::from_slice(&output.stdout).map_err(|_| {
            commit_risk.map_post_dispatch(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned an invalid response; inspect desktop logs",
            ))
        })?;

        if envelope.protocol != PROTOCOL_VERSION || envelope.operation.as_deref() != Some(operation)
        {
            return Err(commit_risk.map_post_dispatch(EngineError::host(
                "engine_protocol_error",
                "Watcher engine returned a mismatched response",
            )));
        }
        if !envelope.ok {
            let error = envelope.error.unwrap_or_else(|| {
                EngineError::host(
                    "engine_protocol_error",
                    "Watcher engine omitted error details",
                )
            });
            eprintln!(
                "watcher engine {operation} failed ({}): {}",
                error.code, error.message
            );
            if error.requires_admission_revocation()
                && let Some(binding) = admission_binding.as_ref()
            {
                (binding.observer)(&binding.token, &error);
            }
            return Err(error.for_frontend());
        }
        if !output.status.success() {
            return Err(commit_risk.map_post_dispatch(EngineError::host(
                "engine_protocol_error",
                "Watcher engine reported success with a failing exit status",
            )));
        }
        let data = envelope.data.ok_or_else(|| {
            commit_risk.map_post_dispatch(EngineError::host(
                "engine_protocol_error",
                "Watcher engine omitted response data",
            ))
        })?;
        #[cfg(windows)]
        mark("success", proof_pid, None);
        Ok(data)
    }
}

#[cfg(test)]
mod inbox_thread_tests;
#[cfg(test)]
mod thread_reads_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mail_account_sent_failure_transport_preserves_and_clears_reason() {
        let mut input = json!({
            "provider": "imap", "account_id": "account", "display_name": "IMAP",
            "address": null, "active": true, "connected": true, "last_check": null,
            "sent_scope": "available", "sent_poll_failure": "unreadable",
            "source_lock_notice": "Source-lock upgrade pending"
        });
        let status: MailAccountStatus = serde_json::from_value(input.clone()).unwrap();
        assert_eq!(status.sent_poll_failure.as_deref(), Some("unreadable"));
        assert_eq!(
            status.source_lock_notice.as_deref(),
            Some("Source-lock upgrade pending")
        );
        let serialized = serde_json::to_value(status).unwrap();
        assert_eq!(serialized["sent_poll_failure"], "unreadable");
        assert_eq!(
            serialized["source_lock_notice"],
            "Source-lock upgrade pending"
        );
        input["sent_poll_failure"] = serde_json::Value::Null;
        input["source_lock_notice"] = serde_json::Value::Null;
        let recovered: MailAccountStatus = serde_json::from_value(input.clone()).unwrap();
        assert_eq!(recovered.sent_poll_failure, None);
        assert_eq!(recovered.source_lock_notice, None);
        input.as_object_mut().unwrap().remove("sent_poll_failure");
        input.as_object_mut().unwrap().remove("source_lock_notice");
        let legacy: MailAccountStatus = serde_json::from_value(input).unwrap();
        assert_eq!(legacy.sent_poll_failure, None);
        assert_eq!(legacy.source_lock_notice, None);
    }

    use std::fs;
    #[cfg(windows)]
    use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
    use std::sync::atomic::{AtomicBool, Ordering};
    #[cfg(windows)]
    use windows_sys::Win32::{
        Foundation::WAIT_TIMEOUT,
        System::Threading::{
            OpenProcess, PROCESS_SYNCHRONIZE, PROCESS_TERMINATE, TerminateProcess,
            WaitForSingleObject,
        },
    };

    #[cfg(windows)]
    // This bounds a hung probe, not product latency. Hosted Windows runners
    // can spend more than ten seconds starting the nested PowerShell process.
    const WINDOWS_PROCESS_PROBE_TIMEOUT: Duration = Duration::from_secs(30);

    #[cfg(windows)]
    struct WindowsTestProcess(u32);

    #[cfg(windows)]
    impl Drop for WindowsTestProcess {
        fn drop(&mut self) {
            // SAFETY: the PID came from the test child. If it is still live,
            // terminate only that disposable probe and wait for handle signal.
            let raw_handle =
                unsafe { OpenProcess(PROCESS_SYNCHRONIZE | PROCESS_TERMINATE, 0, self.0) };
            if raw_handle.is_null() {
                return;
            }
            // SAFETY: OpenProcess returned a non-null, newly owned handle.
            let handle = unsafe { OwnedHandle::from_raw_handle(raw_handle) };
            // SAFETY: the handle grants PROCESS_TERMINATE for this test probe.
            let _ = unsafe { TerminateProcess(handle.as_raw_handle(), 1) };
            // SAFETY: the process handle remains live for this bounded wait.
            let _ = unsafe { WaitForSingleObject(handle.as_raw_handle(), 5_000) };
        }
    }

    #[test]
    fn default_config_matches_python_watcher_location() {
        assert_eq!(
            default_config_path(Path::new("/home/watcher")),
            PathBuf::from("/home/watcher/.config/eom-email-watcher/config.toml")
        );
    }

    #[test]
    fn host_operation_lock_is_exclusive_and_reusable() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let path = directory.path().join("watcher.check.lock");
        let active = HostOperationLock::acquire(&path).expect("first lock acquisition");

        let blocked = HostOperationLock::acquire(&path).expect_err("second lock must contend");
        assert_eq!(blocked.code, "operation_busy");

        drop(active);
        HostOperationLock::acquire(&path).expect("released lock is reusable");
    }

    #[cfg(unix)]
    #[test]
    fn cancellation_wins_spawn_registration_race_and_reaps_child() {
        let cancellation = CancellationToken::new();
        cancellation.cancel();
        let mut command = Command::new("sh");
        command
            .args(["-c", "exec sleep 30"])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);

        let child = EngineChild::spawn(&mut command, std::slice::from_ref(&cancellation))
            .expect("spawn child into cancelled registry");

        assert!(child.try_wait().expect("inspect cancelled child").is_some());
        drop(child);
        cancellation.wait_for_registrations();
    }

    #[cfg(unix)]
    #[test]
    fn cancellation_synchronously_kills_and_reaps_registered_child() {
        let cancellation = CancellationToken::new();
        let mut command = Command::new("sh");
        command
            .args(["-c", "exec sleep 30"])
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);
        let child = EngineChild::spawn(&mut command, std::slice::from_ref(&cancellation))
            .expect("spawn registered child");

        cancellation.cancel();

        assert!(child.try_wait().expect("inspect reaped child").is_some());
        drop(child);
        cancellation.wait_for_registrations();
    }

    #[test]
    fn engine_pipe_drain_preserves_normal_and_large_bounded_output() {
        let normal = b"normal engine output".to_vec();
        let normal_output =
            drain_engine_pipe(io::Cursor::new(normal.clone()), normal.len()).expect("drain normal");
        assert_eq!(normal_output.bytes, normal);
        assert!(!normal_output.overflowed);

        let large = vec![b'x'; 256 * 1024];
        let large_output =
            drain_engine_pipe(io::Cursor::new(large.clone()), large.len()).expect("drain large");
        assert_eq!(large_output.bytes, large);
        assert!(!large_output.overflowed);
    }

    #[test]
    fn engine_pipe_drain_marks_overflow_after_consuming_the_stream() {
        let input = b"diagnostic stderr beyond its bound".to_vec();
        let output = drain_engine_pipe(io::Cursor::new(input), 10).expect("drain stderr");

        assert_eq!(output.bytes, b"diagnostic");
        assert!(output.overflowed);
    }

    #[cfg(unix)]
    #[test]
    fn cancellation_after_primary_exit_kills_pipe_holding_descendant_and_releases_gate() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let first_run = directory.path().join("first-run");
        let primary_pid_path = directory.path().join("primary.pid");
        let descendant_pid_path = directory.path().join("descendant.pid");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
if [ ! -f "$1" ]; then
  : > "$1"
  echo $$ > "$2"
  sleep 30 &
  echo $! > "$3"
fi
printf '%s\n' '{"protocol":1,"ok":true,"operation":"watcher.check","data":{"active":true,"discovered":0,"summarized":0,"fallback_notified":0,"purged":0,"stale_cursor_recovered":false,"pending_notifications":0}}'"#,
                ),
                OsString::from("pipe-holding-descendant-probe"),
                first_run.as_os_str().to_owned(),
                primary_pid_path.as_os_str().to_owned(),
                descendant_pid_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );
        let cancellation = CancellationToken::new();
        let bounded = engine
            .with_request_timeout(Duration::from_secs(5))
            .with_cancellation(cancellation.clone());
        let (sender, receiver) = mpsc::channel();
        let worker = std::thread::spawn(move || {
            sender.send(bounded.check()).expect("send engine result");
        });

        let read_pid = |path: &Path| {
            for _ in 0..100 {
                if let Ok(value) = fs::read_to_string(path)
                    && let Ok(pid) = value.trim().parse::<i32>()
                {
                    return pid;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
            panic!("engine probe did not record {}", path.display());
        };
        let primary_pid = read_pid(&primary_pid_path);
        let descendant_pid = read_pid(&descendant_pid_path);
        for _ in 0..100 {
            // SAFETY: signal 0 only inspects the disposable primary PID.
            if unsafe { libc::kill(primary_pid, 0) } != 0 {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        // SAFETY: signal 0 only inspects the disposable primary PID.
        assert_ne!(unsafe { libc::kill(primary_pid, 0) }, 0);
        // SAFETY: signal 0 only inspects the disposable descendant PID.
        assert_eq!(unsafe { libc::kill(descendant_pid, 0) }, 0);

        let cancelled_at = Instant::now();
        cancellation.cancel();
        let error = receiver
            .recv_timeout(Duration::from_secs(1))
            .expect("cancelled engine request finishes")
            .expect_err("cancelled engine request fails closed");
        worker.join().expect("engine request worker joins");
        cancellation.wait_for_registrations();
        assert_eq!(error.code, "engine_cancelled");
        assert!(cancelled_at.elapsed() < Duration::from_secs(1));
        for _ in 0..100 {
            // SAFETY: signal 0 only inspects the disposable descendant PID.
            if unsafe { libc::kill(descendant_pid, 0) } != 0 {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        // SAFETY: signal 0 only inspects the disposable descendant PID.
        assert_ne!(unsafe { libc::kill(descendant_pid, 0) }, 0);

        let restarted = engine.check().expect("fresh request reuses released gate");
        assert!(restarted.active);
    }

    #[cfg(unix)]
    #[test]
    fn timeout_after_primary_exit_kills_pipe_holding_descendant() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let descendant_pid_path = directory.path().join("descendant.pid");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
sleep 30 &
echo $! > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"watcher.check","data":{"active":true,"discovered":0,"summarized":0,"fallback_notified":0,"purged":0,"stale_cursor_recovered":false,"pending_notifications":0}}'"#,
                ),
                OsString::from("pipe-holding-timeout-probe"),
                descendant_pid_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        )
        .with_request_timeout(Duration::from_millis(100));

        let started = Instant::now();
        let error = engine
            .check()
            .expect_err("pipe-holding descendant must not outlive request timeout");
        assert_eq!(error.code, "engine_timeout");
        assert!(started.elapsed() < Duration::from_secs(1));
        let descendant_pid: i32 = fs::read_to_string(&descendant_pid_path)
            .expect("read descendant pid")
            .trim()
            .parse()
            .expect("parse descendant pid");
        for _ in 0..100 {
            // SAFETY: signal 0 only inspects the disposable descendant PID.
            if unsafe { libc::kill(descendant_pid, 0) } != 0 {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("timed-out pipe-holding descendant {descendant_pid} is still running");
    }

    #[cfg(unix)]
    #[test]
    fn stderr_drain_does_not_corrupt_a_valid_protocol_response() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
printf '%s\n' 'bounded diagnostic' >&2
printf '%s\n' '{"protocol":1,"ok":true,"operation":"watcher.check","data":{"active":true,"discovered":0,"summarized":0,"fallback_notified":0,"purged":0,"stale_cursor_recovered":false,"pending_notifications":0}}'"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        );

        assert!(engine.check().expect("valid response with stderr").active);
    }

    #[test]
    fn watchlist_mutations_fail_closed_when_mailbox_coordinator_stops() {
        let engine = Engine::with_command("unused", Vec::new(), PathBuf::from("unused.toml"));
        let gate = Arc::clone(&engine.mailbox_operation_gate);
        let _ = std::thread::spawn(move || {
            let _guard = gate.lock().expect("acquire mailbox coordinator");
            panic!("poison mailbox coordinator for the boundary probe");
        })
        .join();

        assert_eq!(
            engine
                .add("sender@example.com".into(), None)
                .expect_err("watchlist add must fail closed")
                .code,
            "host_error"
        );
        assert_eq!(
            engine
                .remove("sender@example.com".into())
                .expect_err("watchlist remove must fail closed")
                .code,
            "host_error"
        );
    }

    #[test]
    fn configuration_errors_do_not_expose_paths_to_frontend() {
        let error = EngineError {
            code: "configuration_error".into(),
            message: "Configuration not found: /home/private/config.toml".into(),
            retryable: Some(false),
            mailbox_operation_revision: None,
        };

        assert_eq!(
            error.for_frontend(),
            EngineError {
                code: "configuration_error".into(),
                message: "Watcher configuration is missing or invalid; inspect desktop logs".into(),
                retryable: Some(false),
                mailbox_operation_revision: None,
            }
        );
    }

    #[test]
    fn engine_error_retryability_round_trips_true_false_and_missing() {
        for expected in [Some(true), Some(false), None] {
            let mut value = json!({"code": "failure", "message": "safe message"});
            if let Some(retryable) = expected {
                value["retryable"] = json!(retryable);
            }
            let error: EngineError =
                serde_json::from_value(value).expect("deserialize typed engine error");
            assert_eq!(error.retryable, expected);
            assert_eq!(
                serde_json::to_value(error.for_frontend()).expect("serialize frontend error")["retryable"],
                expected.map_or(serde_json::Value::Null, serde_json::Value::Bool)
            );
        }
    }

    #[test]
    fn config_presence_distinguishes_missing_from_existing_paths() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let config_path = directory.path().join("config.toml");
        let engine = Engine::with_command("unused", Vec::new(), config_path.clone());

        assert!(!engine.config_present().expect("inspect missing config"));
        fs::write(&config_path, "invalid but present").expect("write config marker");
        assert!(engine.config_present().expect("inspect present config"));
    }

    #[cfg(unix)]
    #[test]
    fn broken_config_symlink_is_present_and_never_treated_as_first_run() {
        use std::os::unix::fs::symlink;

        let directory = tempfile::tempdir().expect("temporary directory");
        let config_path = directory.path().join("config.toml");
        symlink(directory.path().join("missing-target"), &config_path)
            .expect("create broken config symlink");
        let engine = Engine::with_command("unused", Vec::new(), config_path);

        assert!(engine.config_present().expect("inspect broken symlink"));
    }

    #[test]
    fn inbox_origin_keeps_optional_attachment_defaults() {
        let item: InboxItem = serde_json::from_value(json!({
            "thread_entry_ref": {"provider": "gmail", "account_id": "gmail-default",
                "mailbox_identity_key": null, "message_id": "message-1"},
            "message_id": "message-1",
            "received_at": "2026-08-29T12:00:00+00:00",
            "sender": "sender@example.com",
            "sender_name": null,
            "subject": "Subject",
            "status": "pending",
            "analysis_at": null,
            "priority": null,
            "summary": null,
            "action_required": null,
            "suggested_action": null,
            "deadline_text": null,
            "deadline_iso": null,
            "confidence": null,
            "attempts": 0,
            "next_retry_at": null,
            "analysis_retryable": null,
            "analysis_error_code": null,
            "analysis_retry_after_seconds": null,
            "fallback_notified_at": null,
            "notified_at": null,
            "last_error": null
        }))
        .expect("inbox row with required origin and without optional attachments remains valid");

        assert!(item.attachments.is_empty());
        assert_eq!(item.calendar_proposal, None);
        assert_eq!(item.category, None);
        assert_eq!(item.body_truncated, None);
        assert_eq!(item.body_analyzed_chars, None);
        assert_eq!(item.body_source_chars, None);
        assert_eq!(item.provider, "gmail");
        assert_eq!(item.account_id, "gmail-default");
    }

    #[test]
    fn inbox_body_truncation_contract_is_typed() {
        let item: InboxItem = serde_json::from_value(json!({
            "thread_entry_ref": {"provider": "gmail", "account_id": "gmail-default",
                "mailbox_identity_key": null, "message_id": "message-1"},
            "message_id": "message-1",
            "received_at": "2026-08-29T12:00:00+00:00",
            "sender": "sender@example.com",
            "sender_name": null,
            "subject": "Subject",
            "status": "analyzed",
            "analysis_at": "2026-08-29T12:01:00+00:00",
            "priority": "normal",
            "summary": "Summary",
            "action_required": 0,
            "suggested_action": null,
            "deadline_text": null,
            "deadline_iso": null,
            "confidence": 0.9,
            "attempts": 0,
            "next_retry_at": null,
            "analysis_retryable": null,
            "analysis_error_code": null,
            "analysis_retry_after_seconds": null,
            "fallback_notified_at": null,
            "notified_at": null,
            "last_error": null,
            "body_truncated": true,
            "body_analyzed_chars": 20000,
            "body_source_chars": 54321
        }))
        .expect("inbox row with body truncation fields");

        assert_eq!(item.body_truncated, Some(true));
        assert_eq!(item.body_analyzed_chars, Some(20_000));
        assert_eq!(item.body_source_chars, Some(54_321));
        let forwarded = serde_json::to_value(&item).expect("serialize inbox row for the desktop");
        assert_eq!(forwarded["body_truncated"], json!(true));
        assert_eq!(forwarded["body_analyzed_chars"], json!(20000));
        assert_eq!(forwarded["body_source_chars"], json!(54321));
    }

    #[test]
    fn inbox_automation_fire_contract_is_typed() {
        let attachment: InboxAttachment = serde_json::from_value(json!({
            "part_id": "2",
            "attachment_id": "attachment-1",
            "filename": "contract.pdf",
            "media_type": "application/pdf",
            "byte_size": 42,
            "automation_fires": [{
                "fire_id": "11111111-1111-4111-8111-111111111111",
                "rule_id": "22222222-2222-4222-8222-222222222222",
                "rule_version": 3,
                "state": "awaiting_confirmation",
                "state_version": 4,
                "reason": "confirmation_required",
                "job_id": null,
                "prepared_identity_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "updated_at": "2026-09-17T09:00:00+00:00"
            }]
        }))
        .expect("automation fire projection must deserialize through the desktop contract");

        assert_eq!(attachment.automation_fires.len(), 1);
        assert_eq!(attachment.automation_fires[0].state_version, 4);
        assert_eq!(
            attachment.automation_fires[0]
                .prepared_identity_sha256
                .as_deref(),
            Some("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
        );
    }

    #[test]
    fn inbox_calendar_proposal_contract_is_typed_without_private_identity() {
        let item: InboxItem = serde_json::from_str(r#"{
            "thread_entry_ref": {"provider": "microsoft365", "account_id": "microsoft365-account",
                "mailbox_identity_key": null, "message_id": "message-1"},
            "message_id": "message-1",
            "provider": "microsoft365",
            "account_id": "microsoft365-account",
            "received_at": "2026-09-07T12:00:00+00:00",
            "sender": "sender@example.com",
            "sender_name": "Sender",
            "subject": "Meeting request",
            "status": "analyzed",
            "analysis_at": "2026-09-07T12:01:00+00:00",
            "category": "scheduling",
            "priority": "normal",
            "summary": "A meeting was requested.",
            "action_required": 1,
            "suggested_action": "Review the meeting proposal.",
            "deadline_text": null,
            "deadline_iso": null,
            "confidence": 0.9,
            "attempts": 0,
            "next_retry_at": null,
            "analysis_retryable": null,
            "analysis_error_code": null,
            "analysis_retry_after_seconds": null,
            "fallback_notified_at": null,
            "notified_at": null,
            "last_error": null,
            "attachments": [],
            "calendar_proposal": {
                "run_id": "run-1",
                "state": "awaiting_confirmation",
                "state_version": 4,
                "proposal_version": 1,
                "proposal_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "status": "accepted",
                "provider": "microsoft365",
                "account_id": "microsoft365-account",
                "account_display_name": "Microsoft 365",
                "account_address": "owner@example.com",
                "subject": "Meeting request",
                "attendees": ["jane@example.com"],
                "start": "2026-09-08T10:00:00-05:00",
                "end": "2026-09-08T10:30:00-05:00",
                "timezone": "America/Chicago",
                "suggestion_reason": "All attendees are available.",
                "empty_reason": null,
                "observed_at": "2026-09-07T13:00:00+00:00",
                "expires_at": "2026-09-07T13:15:00+00:00"
            }
        }"#)
        .expect("calendar proposal preview must cross the typed desktop boundary");

        let proposal = item.calendar_proposal.expect("calendar proposal");
        assert_eq!(proposal.state, "awaiting_confirmation");
        assert_eq!(proposal.status, "accepted");
        assert_eq!(proposal.attendees, vec!["jane@example.com"]);
        assert_eq!(proposal.timezone.as_deref(), Some("America/Chicago"));
        assert_eq!(
            proposal.account_address.as_deref(),
            Some("owner@example.com")
        );
    }

    #[test]
    fn calendar_write_outcome_survives_inbox_without_proposal() {
        for status in [
            "authorized",
            "writing",
            "unresolved",
            "reconciling",
            "completed",
            "failed",
            "cancelled",
        ] {
            let outcome = json!({
                "run_id": "11111111-1111-4111-8111-111111111111", "state_version": 6,
                "transaction_id": "22222222-2222-4222-8222-222222222222",
                "status": status,
                "failure_code": if status == "cancelled" { Some("thread_unfollowed") } else { None },
                "graph_event_id": if status == "completed" { Some("created-event") } else { None }
            });
            let item: InboxItem = serde_json::from_value(json!({
                "thread_entry_ref": {"provider": "gmail", "account_id": "gmail-default",
                    "mailbox_identity_key": null, "message_id": "message-1"},
                "message_id": "message-1", "received_at": "2026-09-07T12:00:00+00:00",
                "sender": "sender@example.com", "subject": "Meeting request",
                "status": "analyzed", "attempts": 0,
                "calendar_proposal": null, "calendar_write_outcome": outcome.clone()
            }))
            .expect("deserialize retained-header calendar outcome");
            let forwarded = serde_json::to_value(item).expect("serialize inbox for webview");
            assert_eq!(
                forwarded["calendar_write_outcome"], outcome,
                "Native inbox transport discarded calendar status after payload cleanup"
            );
            assert!(forwarded["calendar_proposal"].is_null());
        }
    }

    #[test]
    fn calendar_write_outcome_survives_decision_roundtrip() {
        let outcome = json!({
            "run_id": "11111111-1111-4111-8111-111111111111", "state_version": 6,
            "transaction_id": "22222222-2222-4222-8222-222222222222",
            "status": "cancelled", "failure_code": "thread_unfollowed", "graph_event_id": null
        });
        let decision: CalendarDecisionResult = serde_json::from_value(json!({
            "run_id": "11111111-1111-4111-8111-111111111111", "state": "source_unavailable",
            "state_version": 6, "failure_code": "source_unavailable", "graph_event_id": null,
            "calendar_write_outcome": outcome.clone()
        }))
        .expect("deserialize cancelled calendar decision");
        let forwarded =
            serde_json::to_value(decision).expect("serialize calendar decision for webview");
        assert_eq!(
            forwarded["calendar_write_outcome"], outcome,
            "Native decision transport discarded the typed cancellation outcome"
        );
    }

    #[test]
    fn calendar_write_outcome_allows_legacy_absence_but_refuses_partial_identity() {
        let legacy = json!({
            "run_id": "11111111-1111-4111-8111-111111111111", "state": "declined",
            "state_version": 6, "failure_code": null, "graph_event_id": null
        });
        let decision: CalendarDecisionResult = serde_json::from_value(legacy.clone()).unwrap();
        assert!(decision.calendar_write_outcome.is_none());
        for invalid in [
            json!({"status": "cancelled"}),
            json!(false),
            json!(""),
            json!([]),
        ] {
            let mut mixed = legacy.clone();
            mixed["calendar_write_outcome"] = invalid;
            assert!(serde_json::from_value::<CalendarDecisionResult>(mixed).is_err());
        }
    }

    #[test]
    fn inbox_calendar_no_suggestions_contract_is_typed() {
        let proposal: CalendarProposalPreview = serde_json::from_str(
            r#"{
            "run_id": "run-1",
            "state": "manual_review",
            "state_version": 5,
            "proposal_version": 1,
            "proposal_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "status": "no_suggestions",
            "provider": "microsoft365",
            "account_id": "microsoft365-account",
            "account_display_name": "Microsoft 365",
            "account_address": "owner@example.com",
            "subject": "Meeting request",
            "attendees": ["jane@example.com"],
            "start": null,
            "end": null,
            "timezone": null,
            "suggestion_reason": null,
            "empty_reason": "No common time.",
            "observed_at": "2026-09-07T13:00:00+00:00",
            "expires_at": null
        }"#,
        )
        .expect("no-suggestions review must cross the typed desktop boundary");

        assert_eq!(proposal.state, "manual_review");
        assert_eq!(proposal.empty_reason.as_deref(), Some("No common time."));
        assert_eq!(proposal.start, None);
    }

    #[test]
    fn native_removal_counts_survive_the_boundary_without_recounting() {
        for completed in [0_u64, 1] {
            let data = json!({
                "deleted": completed,
                "request_id": "opaque-backend-key",
                "intent_ids": ["opaque-intent"],
                "outcome": "deferred",
                "requested": 2,
                "completed": completed,
                "pending": 2 - completed,
                "message": "Deletion pending until the local upgrade completes"
            });
            let response: InboxClear =
                serde_json::from_value(data.clone()).expect("deserialize accepted deferred clear");
            assert_eq!(
                serde_json::to_value(response).expect("serialize clear for webview"),
                data,
                "Native transport dropped or replaced the backend's frozen counts"
            );
        }
    }

    #[test]
    fn native_removal_boundary_rejects_retired_refusal_outcomes() {
        for outcome in ["partial", "refused"] {
            let data = json!({
                "deleted": 0,
                "request_id": "opaque-backend-key",
                "intent_ids": ["opaque-intent"],
                "outcome": outcome,
                "requested": 1,
                "completed": 0,
                "pending": 1,
                "message": "Deletion pending until the local upgrade completes"
            });
            assert!(
                serde_json::from_value::<InboxClear>(data).is_err(),
                "Retired refusal outcome was accepted as a current removal result"
            );
        }
    }

    #[cfg(unix)]
    fn native_removal_engine(directory: &Path, data: Value) -> Engine {
        Engine::with_command(
            "python3",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"import json,sys
request=json.load(sys.stdin)
with open(sys.argv[1], 'a', encoding='utf-8') as capture:
    capture.write(json.dumps(request)+'\n')
print(json.dumps({'protocol':1,'ok':True,'operation':request['operation'],'data':json.loads(sys.argv[2])}))"#,
                ),
                directory.join("requests.jsonl").into_os_string(),
                OsString::from(data.to_string()),
            ],
            PathBuf::from("unused.toml"),
        )
    }

    #[cfg(unix)]
    fn native_removal_requests(directory: &Path) -> Vec<Value> {
        fs::read_to_string(directory.join("requests.jsonl"))
            .expect("read captured requests")
            .lines()
            .map(|line| serde_json::from_str(line).expect("decode captured request"))
            .collect()
    }

    fn native_journal_engine(directory: &Path) -> Engine {
        let script = r#"
import json,sys
request=json.load(sys.stdin)
with open(sys.argv[2],'a',encoding='utf-8') as log: log.write(json.dumps(request)+'\n')
if request['operation']=='host.operation_lock': data={'path':sys.argv[1]}
elif request['operation']=='inbox.removal.prepare':
 import uuid
 data={'request_id':'opaque-'+uuid.uuid4().hex}
elif request['operation']=='inbox.removal.status':
 from pathlib import Path
 status=Path(sys.argv[1]).parent/'status.json'
 error=Path(sys.argv[1]).parent/'status-error.json'
 if error.exists() or not status.exists():
  failure=json.loads(error.read_text()) if error.exists() else {'code':'not_found','message':'Local removal request was not found'}
  print(json.dumps({'protocol':1,'ok':False,'operation':request['operation'],'error':failure}))
  sys.exit(0)
 data=json.loads(status.read_text());data['request_id']=request['payload']['request_id']
elif request['operation']=='inbox.clear':
 data={'request_id':request['payload']['request_id'],'intent_ids':[],'outcome':'completed',
       'requested':0,'completed':0,'pending':0,'message':None,'deleted':0}
elif request['operation']=='inbox.delete':
 data={'request_id':request['payload']['request_id'],'intent_ids':[],'outcome':'completed',
       'requested':0,'completed':0,'pending':0,'message':None,'deleted':True,
       'message_id':request['payload']['message_id']}
else: raise AssertionError(request)
print(json.dumps({'protocol':1,'ok':True,'operation':request['operation'],'data':data}))
"#;
        Engine::with_command(
            if cfg!(windows) { "python" } else { "python3" },
            vec![
                "-c".into(),
                script.into(),
                directory
                    .join("watcher.sqlite3.check.lock")
                    .into_os_string(),
                directory.join("journal-rpc.jsonl").into_os_string(),
            ],
            directory.join("config.toml"),
        )
    }

    #[test]
    fn native_journal_saved_mutations_preserve_keys_and_literal_parameters() {
        for kind in ["clear", "delete"] {
            let directory = tempfile::tempdir().unwrap();
            let engine = native_journal_engine(directory.path());
            let id = (kind == "delete").then(|| " literal id ".to_string());
            let prepared = engine
                .prepare_saved_inbox_removal(kind.into(), id.clone())
                .unwrap();
            if kind == "clear" {
                let result = engine
                    .clear_saved_inbox(prepared.request_id.clone())
                    .unwrap();
                assert_eq!(result.removal.request_id, prepared.request_id);
            } else {
                let result = engine
                    .delete_saved_inbox_item(id.clone().unwrap(), prepared.request_id.clone())
                    .unwrap();
                assert_eq!(result.message_id, id.unwrap());
                assert_eq!(result.removal.request_id, prepared.request_id);
            }
            let requests =
                crate::inbox_removal::read(&directory.path().join("watcher.sqlite3.check.lock"))
                    .unwrap();
            assert_eq!(
                requests.len(),
                1,
                "Mutation must retain recovery identity until acknowledged"
            );
            assert_eq!(requests[0].request_id, prepared.request_id);
            let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
            let operations: Vec<Value> = calls
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect();
            assert_eq!(
                operations.last().unwrap()["payload"]["request_id"],
                prepared.request_id
            );
        }
    }

    #[test]
    fn native_journal_prepare_or_mutation_failure_preserves_corrupt_file_and_never_mutates() {
        let directory = tempfile::tempdir().unwrap();
        let engine = native_journal_engine(directory.path());
        let path = directory
            .path()
            .join("watcher.sqlite3.check.removal-requests.json");
        fs::write(&path, b"unreadable recovery data").unwrap();
        assert_eq!(
            engine
                .prepare_saved_inbox_removal("clear".into(), None)
                .unwrap_err()
                .code,
            "host_error"
        );
        assert_eq!(
            engine.clear_saved_inbox("old key".into()).unwrap_err().code,
            "host_error"
        );
        assert_eq!(fs::read(path).unwrap(), b"unreadable recovery data");
        let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
        for line in calls.lines() {
            let request: Value = serde_json::from_str(line).unwrap();
            assert!(matches!(
                request["operation"].as_str(),
                Some("host.operation_lock" | "inbox.removal.prepare")
            ));
        }
    }

    #[test]
    fn native_journal_mailbox_gate_uses_the_same_operation_deadline() {
        for expired in [false, true] {
            let deadline = if expired {
                Instant::now() - Duration::from_secs(1)
            } else {
                Instant::now() + Duration::from_secs(30)
            };
            let engine = Engine::with_command("unused", vec![], PathBuf::from("unused.toml"))
                .with_operation_deadline(deadline);
            let outcome = engine.mailbox_operation_lock();
            if expired {
                assert!(
                    outcome.is_err(),
                    "Mailbox gate ignored expired operation deadline"
                );
            } else {
                assert!(
                    outcome.unwrap().1.is_some(),
                    "Mailbox gate lost operation deadline"
                );
            }
        }
    }

    #[test]
    fn native_journal_expired_operation_deadline_cannot_spawn_or_be_extended() {
        let engine = Engine::with_command("must-not-execute", vec![], PathBuf::from("unused.toml"))
            .with_operation_deadline(Instant::now() - Duration::from_secs(1))
            .with_operation_deadline(Instant::now() + Duration::from_secs(30));
        assert_eq!(
            engine
                .prepare_inbox_removal("clear".into(), None)
                .unwrap_err()
                .code,
            "engine_timeout"
        );
    }

    #[test]
    fn native_journal_recovery_reads_only_status_and_preserves_separate_pending_keys() {
        let directory = tempfile::tempdir().unwrap();
        let engine = native_journal_engine(directory.path());
        let first = engine
            .prepare_saved_inbox_removal("delete".into(), Some(" literal id ".into()))
            .unwrap();
        let second = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .unwrap();
        assert_ne!(first.request_id, second.request_id);
        fs::write(directory.path().join("status.json"),serde_json::to_vec(&json!({
            "intent_ids":["first-intent"],"outcome":"deferred",
            "requested":1,"completed":0,"pending":1,"message":"Deletion pending until the local upgrade completes"
        })).unwrap()).unwrap();
        let recovered = engine
            .recover_inbox_removal_status(
                first.request_id.clone(),
                Some("clear".into()),
                Some("wrong".into()),
            )
            .unwrap();
        assert_eq!(
            (recovered.requested, recovered.completed, recovered.pending),
            (1, 0, 1)
        );
        assert_eq!(recovered.request_id, first.request_id);
        assert_eq!(engine.saved_inbox_removals().unwrap().len(), 2);
        let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
        let calls: Vec<Value> = calls
            .lines()
            .map(|line| serde_json::from_str(line).unwrap())
            .collect();
        assert!(
            !calls
                .iter()
                .any(|r| r["operation"] == "inbox.clear" || r["operation"] == "inbox.delete")
        );
        let status = calls
            .iter()
            .find(|r| r["operation"] == "inbox.removal.status")
            .unwrap();
        assert_eq!(
            status["payload"],
            json!({"request_id":first.request_id,"kind":"delete","message_id":" literal id "})
        );
    }

    #[test]
    fn native_journal_bookkeeping_render_ack_retires_only_settled_identity() {
        for (outcome, requested, completed, pending, kept) in [
            ("deferred", 2, 1, 1, 1),
            ("completed", 1, 1, 0, 0),
            ("completed", 0, 0, 0, 0),
        ] {
            let directory = tempfile::tempdir().unwrap();
            let engine = native_journal_engine(directory.path());
            let prepared = engine
                .prepare_saved_inbox_removal("clear".into(), None)
                .unwrap();
            fs::write(directory.path().join("status.json"), serde_json::to_vec(&json!({
                "request_id": prepared.request_id, "intent_ids": [], "outcome": outcome,
                "requested": requested, "completed": completed, "pending": pending, "message": null
            })).unwrap()).unwrap();
            let found = engine
                .recover_inbox_removal_status(prepared.request_id.clone(), None, None)
                .unwrap();
            assert_eq!(
                (found.requested, found.completed, found.pending),
                (requested, completed, pending)
            );
            assert_eq!(
                engine.saved_inbox_removals().unwrap().len(),
                1,
                "A status read is not a render acknowledgement"
            );
            let restarted = native_journal_engine(directory.path());
            assert_eq!(restarted.saved_inbox_removals().unwrap().len(), 1);
            restarted
                .acknowledge_rendered_inbox_removal(prepared.request_id)
                .unwrap();
            assert_eq!(restarted.saved_inbox_removals().unwrap().len(), kept);
            let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
            assert!(
                !calls
                    .lines()
                    .map(|line| serde_json::from_str::<Value>(line).unwrap())
                    .any(|call| call["operation"] == "inbox.clear"
                        || call["operation"] == "inbox.delete")
            );
        }
    }

    #[test]
    fn native_journal_bookkeeping_ack_refuses_busy_before_status_or_discard() {
        let directory = tempfile::tempdir().unwrap();
        let engine = native_journal_engine(directory.path());
        let prepared = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .unwrap();
        fs::write(
            directory.path().join("status.json"),
            serde_json::to_vec(&json!({
                "request_id": prepared.request_id, "intent_ids": [], "outcome": "completed",
                "requested": 1, "completed": 1, "pending": 0, "message": null
            }))
            .unwrap(),
        )
        .unwrap();
        let lock = directory.path().join("watcher.sqlite3.check.lock");
        let busy = HostOperationLock::acquire(&lock).unwrap();
        assert_eq!(
            engine
                .acknowledge_rendered_inbox_removal(prepared.request_id.clone())
                .unwrap_err()
                .code,
            "operation_busy"
        );
        assert_eq!(engine.saved_inbox_removals().unwrap().len(), 1);
        let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
        assert!(
            !calls
                .lines()
                .map(|line| serde_json::from_str::<Value>(line).unwrap())
                .any(|call| call["operation"] == "inbox.removal.status")
        );
        drop(busy);
        engine
            .acknowledge_rendered_inbox_removal(prepared.request_id)
            .unwrap();
        assert!(engine.saved_inbox_removals().unwrap().is_empty());
    }

    #[test]
    fn native_journal_bookkeeping_invalid_key_discards_only_client_identity() {
        for message in [
            "Local removal request key has expired; start a new request",
            "Malformed removal key",
        ] {
            let directory = tempfile::tempdir().unwrap();
            let engine = native_journal_engine(directory.path());
            let prepared = engine
                .prepare_saved_inbox_removal("clear".into(), None)
                .unwrap();
            fs::write(
                directory.path().join("status-error.json"),
                serde_json::to_vec(&json!({
                    "code": "invalid_request", "message": message
                }))
                .unwrap(),
            )
            .unwrap();
            let result = engine.recover_inbox_removal_status(prepared.request_id, None, None);
            assert_eq!(result.unwrap_err().code, "invalid_request");
            assert!(engine.saved_inbox_removals().unwrap().is_empty());
            assert!(
                native_journal_engine(directory.path())
                    .saved_inbox_removals()
                    .unwrap()
                    .is_empty()
            );
            let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
            assert!(
                !calls
                    .lines()
                    .map(|line| serde_json::from_str::<Value>(line).unwrap())
                    .any(|call| call["operation"] == "inbox.clear"
                        || call["operation"] == "inbox.delete")
            );
        }
    }

    #[test]
    fn native_journal_transient_or_unclassified_lookup_keeps_recovery_identity() {
        for code in ["runtime_error", "operation_busy", "not_found_extra"] {
            let directory = tempfile::tempdir().unwrap();
            let engine = native_journal_engine(directory.path());
            let prepared = engine
                .prepare_saved_inbox_removal("clear".into(), None)
                .unwrap();
            fs::write(
                directory.path().join("status-error.json"),
                serde_json::to_vec(&json!({
                    "code":code,"message":"existing backend error"
                }))
                .unwrap(),
            )
            .unwrap();
            assert_eq!(
                engine
                    .recover_inbox_removal_status(prepared.request_id, None, None)
                    .unwrap_err()
                    .code,
                code
            );
            assert_eq!(engine.saved_inbox_removals().unwrap().len(), 1);
        }
    }

    #[test]
    fn native_journal_recovery_never_classifies_an_accepting_request_as_not_found() {
        let directory = tempfile::tempdir().unwrap();
        let engine = native_journal_engine(directory.path());
        let prepared = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .unwrap();
        let lock = directory.path().join("watcher.sqlite3.check.lock");
        let _accepting = HostOperationLock::acquire(&lock).unwrap();
        let result =
            engine.recover_inbox_removal_status(prepared.request_id, Some("clear".into()), None);
        let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
        assert!(
            !calls.lines().any(|line| {
                let request: Value = serde_json::from_str(line).unwrap();
                request["operation"] == "inbox.removal.status"
            }),
            "Status RPC ran before acceptance fence"
        );
        assert_eq!(result.unwrap_err().code, "operation_busy");
        assert_eq!(crate::inbox_removal::read(&lock).unwrap().len(), 1);
    }

    #[test]
    fn native_journal_not_found_removes_dispatch_authority_before_a_queued_mutation() {
        let directory = tempfile::tempdir().unwrap();
        let engine = native_journal_engine(directory.path());
        let prepared = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .unwrap();
        let result = engine.recover_inbox_removal_status(
            prepared.request_id.clone(),
            Some("clear".into()),
            None,
        );
        assert_eq!(result.unwrap_err().code, "not_found");
        let refused = engine.clear_saved_inbox(prepared.request_id).is_err();
        let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
        assert!(
            !calls.lines().any(|line| {
                let request: Value = serde_json::from_str(line).unwrap();
                request["operation"] == "inbox.clear"
            }),
            "Discarded request key reached mutation RPC"
        );
        assert!(refused);
    }

    #[test]
    fn native_journal_unsaved_keys_never_reach_mutation_rpc() {
        for kind in ["clear", "delete"] {
            let directory = tempfile::tempdir().unwrap();
            let engine = native_journal_engine(directory.path());
            let failed = if kind == "clear" {
                engine.clear_saved_inbox("discarded-key".into()).is_err()
            } else {
                engine
                    .delete_saved_inbox_item(" literal id ".into(), "discarded-key".into())
                    .is_err()
            };
            let calls = fs::read_to_string(directory.path().join("journal-rpc.jsonl")).unwrap();
            assert!(
                !calls.lines().any(|line| {
                    let request: Value = serde_json::from_str(line).unwrap();
                    request["operation"] == "inbox.clear" || request["operation"] == "inbox.delete"
                }),
                "Unsaved request key reached mutation RPC"
            );
            assert!(failed);
        }
    }

    #[test]
    fn native_removal_prepare_is_durable_before_returning_the_key() {
        let directory = tempfile::tempdir().unwrap();
        let lock_path = directory.path().join("watcher.sqlite3.check.lock");
        let journal_path = lock_path.with_extension("removal-requests.json");
        let script = r#"
import json,sys
request=json.load(sys.stdin)
if request['operation']=='host.operation_lock':
 data={'path':sys.argv[1]}
else:
 assert request['operation']=='inbox.removal.prepare',request
 data={'request_id':'opaque-backend-key'}
print(json.dumps({'protocol':1,'ok':True,'operation':request['operation'],'data':data}))
"#;
        let engine = Engine::with_command(
            if cfg!(windows) { "python" } else { "python3" },
            vec!["-c".into(), script.into(), lock_path.into_os_string()],
            directory.path().join("config.toml"),
        );
        let prepared = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .unwrap();
        assert!(
            journal_path.is_file(),
            "Returned request key is not durable"
        );
        let saved: Value = serde_json::from_slice(&fs::read(journal_path).unwrap()).unwrap();
        assert_eq!(
            saved["requests"],
            json!([{
                "request_id": prepared.request_id, "kind": "clear", "message_id": null,
            }])
        );
    }

    #[cfg(unix)]
    #[test]
    fn native_removal_prepare_and_status_forward_opaque_identity_and_parameters() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let prepared = native_removal_engine(directory.path(), json!({"request_id":"opaque-key"}))
            .prepare_inbox_removal("delete".into(), Some(" literal-id ".into()))
            .expect("prepare deletion key");
        assert_eq!(prepared.request_id, "opaque-key");
        let data = json!({
            "request_id": "opaque-key", "intent_ids": ["frozen-intent"],
            "outcome": "deferred", "requested": 1, "completed": 0, "pending": 1,
            "message": "Deletion pending until the local upgrade completes"
        });
        for parameters in [true, false] {
            let status = native_removal_engine(directory.path(), data.clone())
                .inbox_removal_status(
                    prepared.request_id.clone(),
                    parameters.then(|| "delete".into()),
                    parameters.then(|| " literal-id ".into()),
                )
                .expect("read persisted removal status");
            assert_eq!(serde_json::to_value(status).unwrap(), data);
        }
        let requests = native_removal_requests(directory.path());
        assert_eq!(
            requests.len(),
            3,
            "status must not issue a new prepare or mutation"
        );
        assert_eq!(requests[0]["operation"], "inbox.removal.prepare");
        assert_eq!(
            requests[0]["payload"],
            json!({"kind":"delete","message_id":" literal-id "})
        );
        assert_eq!(requests[1]["operation"], "inbox.removal.status");
        assert_eq!(
            requests[1]["payload"],
            json!({
                "request_id":"opaque-key", "kind":"delete", "message_id":" literal-id "
            })
        );
        assert_eq!(requests[2]["operation"], "inbox.removal.status");
        assert_eq!(requests[2]["payload"], json!({"request_id":"opaque-key"}));
    }

    #[cfg(unix)]
    #[test]
    fn native_removal_mutations_forward_the_saved_key_and_return_deferred_receipts() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let data = json!({
            "request_id": "saved-key", "intent_ids": ["frozen-intent"],
            "outcome": "deferred", "requested": 1, "completed": 0, "pending": 1,
            "message": "Deletion pending until the local upgrade completes"
        });
        let mut clear_data = data.clone();
        clear_data["deleted"] = json!(0);
        let clear = native_removal_engine(directory.path(), clear_data.clone())
            .clear_inbox("saved-key".into())
            .expect("deferred clear is an accepted result");
        assert_eq!(serde_json::to_value(clear).unwrap(), clear_data);
        let mut delete_data = data.clone();
        delete_data["deleted"] = json!(false);
        delete_data["message_id"] = json!("message-1");
        let deleted = native_removal_engine(directory.path(), delete_data.clone())
            .delete_inbox_item("message-1".into(), "saved-key".into())
            .expect("deferred delete is an accepted result");
        assert_eq!(serde_json::to_value(deleted).unwrap(), delete_data);
        let requests = native_removal_requests(directory.path());
        assert_eq!(requests.len(), 2);
        assert_eq!(requests[0]["operation"], "inbox.clear");
        assert_eq!(requests[0]["payload"], json!({"request_id":"saved-key"}));
        assert_eq!(requests[1]["operation"], "inbox.delete");
        assert_eq!(
            requests[1]["payload"],
            json!({
                "request_id":"saved-key", "message_id":"message-1"
            })
        );
        delete_data["message_id"] = json!("different-message");
        let error = native_removal_engine(directory.path(), delete_data)
            .delete_inbox_item("message-1".into(), "saved-key".into())
            .expect_err("mismatched deletion identity must still be refused");
        assert_eq!(error.code, "engine_protocol_error");
    }

    #[test]
    fn native_removal_boundary_rejects_missing_keys_and_non_numeric_counts() {
        let data = json!({
            "deleted":0, "request_id":"opaque-key", "intent_ids":["intent"],
            "outcome":"deferred", "requested":1, "completed":0, "pending":1,
            "message":"Deletion pending until the local upgrade completes"
        });
        let mut missing = data.clone();
        missing.as_object_mut().unwrap().remove("request_id");
        assert!(serde_json::from_value::<InboxClear>(missing).is_err());
        for field in ["requested", "completed", "pending"] {
            for invalid in [json!(false), json!("0"), json!(-1), Value::Null] {
                let mut malformed = data.clone();
                malformed[field] = invalid;
                assert!(serde_json::from_value::<InboxClear>(malformed).is_err());
            }
        }
    }

    #[test]
    fn inbox_query_and_page_contract_are_typed() {
        let query: InboxQuery = serde_json::from_value(json!({
            "limit": 25, "cursor": "opaque-cursor", "provider": "gmail",
            "account_id": "gmail-default", "sender": "billing@example.com",
            "sender_query": "billing", "priority": "high", "category": "invoice",
            "status": "analyzed", "keyword": "overdue"
        }))
        .expect("deserialize inbox query");
        assert_eq!(
            serde_json::to_value(query).expect("serialize inbox query"),
            json!({
                "limit": 25,
                "cursor": "opaque-cursor",
                "provider": "gmail",
                "account_id": "gmail-default",
                "sender": "billing@example.com",
                "sender_query": "billing",
                "priority": "high",
                "category": "invoice",
                "status": "analyzed",
                "keyword": "overdue"
            })
        );

        let page: InboxPage = serde_json::from_value(json!({
            "items": [],
            "next_cursor": "next-page"
        }))
        .expect("deserialize inbox page");
        assert_eq!(page.items, vec![]);
        assert_eq!(page.next_cursor.as_deref(), Some("next-page"));

        let deletion: InboxDeletion = serde_json::from_value(json!({
            "deleted": true,
            "message_id": "message-1",
            "request_id": "opaque-delete-key",
            "intent_ids": ["delete-intent"],
            "outcome": "completed",
            "requested": 1, "completed": 1, "pending": 0, "message": null
        }))
        .expect("deserialize inbox deletion");
        assert!(deletion.deleted);
        assert_eq!(deletion.message_id, "message-1");
        assert_eq!(deletion.removal.completed, 1);

        let cleared: InboxClear = serde_json::from_value(json!({
            "deleted": 3,
            "request_id": "opaque-clear-key",
            "intent_ids": ["clear-intent"],
            "outcome": "completed",
            "requested": 3, "completed": 3, "pending": 0, "message": null
        }))
        .expect("deserialize inbox clear result");
        assert_eq!(cleared.deleted, 3);
        assert_eq!(cleared.removal.outcome, InboxRemovalOutcome::Completed);
        let deferred_data = json!({
            "deleted": 1,
            "request_id": "opaque-clear-key",
            "intent_ids": ["clear-intent"],
            "outcome": "deferred",
            "requested": 2, "completed": 1, "pending": 1,
            "message": "Deletion pending until the local upgrade completes"
        });
        let deferred: InboxClear =
            serde_json::from_value(deferred_data.clone()).expect("deserialize deferred clear");
        let webview = serde_json::to_value(deferred).expect("serialize clear for webview");
        assert_eq!(webview, deferred_data);
    }

    #[cfg(unix)]
    #[test]
    fn vendor_removal_notice_reaches_webview() {
        let notice = "Saved. Removing this thread's stored email text is waiting for the local upgrade to finish; it will finish automatically.";
        for operation in ["vendors.addresses.remove", "vendors.delete"] {
            for held in [false, true] {
                let mut data = if operation == "vendors.delete" {
                    json!({"deleted": true, "vendor_id": "vendor", "addresses": []})
                } else {
                    json!({"item": {"vendor_id": "vendor", "display_name": "Vendor", "addresses": []}})
                };
                if held {
                    data["notice"] = json!(notice);
                }
                let response =
                    json!({"protocol": 1, "ok": true, "operation": operation, "data": data});
                let engine = Engine::with_command(
                    "python3",
                    vec![
                        OsString::from("-c"),
                        OsString::from("import sys; sys.stdin.read(); print(sys.argv[1])"),
                        OsString::from(response.to_string()),
                    ],
                    PathBuf::from("unused.toml"),
                );
                let webview = if operation == "vendors.delete" {
                    serde_json::to_value(engine.delete_vendor("vendor".into(), false).unwrap())
                } else {
                    serde_json::to_value(
                        engine
                            .remove_vendor_address("vendor".into(), "a@example.com".into(), false)
                            .unwrap(),
                    )
                }
                .unwrap();
                if held {
                    assert_eq!(webview["notice"], notice);
                } else {
                    assert!(webview.get("notice").is_none());
                }
            }
        }
    }

    #[cfg(unix)]
    #[test]
    fn inbox_query_forwards_sender_to_engine() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"inbox.query","data":{"items":[],"next_cursor":null}}'"#,
                ),
                OsString::from("engine-inbox-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );
        let query: InboxQuery = serde_json::from_value(json!({
            "limit": 25, "sender": "bob@acme.com"
        }))
        .expect("deserialize exact sender query");
        engine
            .query_inbox(query)
            .expect("query inbox through engine request");
        let request: Value =
            serde_json::from_slice(&fs::read(request_path).expect("read captured engine request"))
                .expect("decode captured engine request");
        assert_eq!(request["payload"]["sender"], "bob@acme.com");
    }

    #[test]
    fn watched_sender_admission_state_is_typed() {
        let sender: WatchedSender = serde_json::from_value(json!({
            "email": "legacy@example.com",
            "name": null,
            "admission_active": false
        }))
        .expect("deserialize watched sender");
        assert_eq!(
            sender,
            WatchedSender {
                email: "legacy@example.com".into(),
                name: None,
                admission_active: false,
            }
        );
    }

    #[cfg(unix)]
    #[test]
    fn attachment_capabilities_roundtrip_preserves_fixed_metadata() {
        let directory = tempfile::tempdir().unwrap();
        for (value, value_type) in [
            (json!(""), "string"),
            (json!(0), "integer"),
            (json!(false), "boolean"),
        ] {
            let response = json!({"protocol": 1, "ok": true,
            "operation": "connect.attachment.capabilities", "data": {"diagnostic": null,
            "items": [{"protocol_version": 2,
                "acknowledged_manifest_features": ["fixed-parameters-v1"],
                "provider": {"app_id": "fixture", "name": "Fixture", "version": "1.0.0",
                    "instance_id": "11111111-1111-4111-8111-111111111111"},
                "capability": {"id": "document.translate", "version": "1.0",
                    "action": {"label": "Translate", "description": "Fixture"},
                    "accepts": [], "produces": [],
                    "parameters": [{"name": "pin", "value_type": value_type,
                        "required": true, "label": "Pin", "description": "Fixture",
                        "fixed_value": value}],
                    "effects": {"external": false, "confirmation_required": false}}
            }]}});
            let path = directory.path().join("response.json");
            fs::write(&path, serde_json::to_vec(&response).unwrap()).unwrap();
            let engine = Engine::with_command(
                "sh",
                vec![
                    OsString::from("-c"),
                    OsString::from("cat >/dev/null; cat \"$1\""),
                    OsString::from("fixture"),
                    path.as_os_str().to_owned(),
                ],
                PathBuf::from("unused.toml"),
            );
            let result = engine
                .attachment_capabilities("m".into(), "2".into())
                .unwrap();
            assert_eq!(serde_json::to_value(result).unwrap(), response["data"]);
        }
    }

    #[test]
    fn connect_parameter_roundtrip_preserves_fixed_values() {
        for value in [json!(""), json!(0), json!(false)] {
            let raw = json!({"name": "pin", "value_type": "string", "required": true,
                "label": "Pin", "description": "Fixture", "fixed_value": value});
            let parameter: ConnectParameter = serde_json::from_value(raw.clone()).unwrap();
            assert_eq!(serde_json::to_value(parameter).unwrap(), raw);
        }
        let legacy = json!({"name": "pin", "value_type": "string", "required": true,
            "label": "Pin", "description": "Fixture"});
        let parameter: ConnectParameter = serde_json::from_value(legacy.clone()).unwrap();
        assert_eq!(serde_json::to_value(parameter).unwrap(), legacy);
    }

    #[test]
    fn protocol_v2_capabilities_and_durable_results_are_typed() {
        let capabilities: ConnectCapabilities = serde_json::from_value(json!({
            "items": [{
                "protocol_version": 2,
                "provider": {
                    "app_id": "document-summarizer",
                    "name": "Document Summarizer",
                    "version": "0.1.0",
                    "instance_id": "11111111-1111-4111-8111-111111111111"
                },
                "capability": {
                    "id": "document.summarize",
                    "version": "1.0",
                    "action": {
                        "label": "Summarize",
                        "description": "Create a local summary."
                    },
                    "accepts": [{"media_type": "application/pdf", "max_bytes": 1024}],
                    "produces": ["application/vnd.local-connect.document-summary+json"],
                    "parameters": [],
                    "effects": {"external": false, "confirmation_required": false}
                }
            }],
            "diagnostic": null
        }))
        .expect("deserialize generic capability catalog");
        assert_eq!(capabilities.items[0].protocol_version, 2);
        assert_eq!(capabilities.items[0].provider.name, "Document Summarizer");

        let result: AttachmentCapabilityResult = serde_json::from_value(json!({
            "job_id": "22222222-2222-4222-8222-222222222222",
            "protocol_version": 2,
            "capability_id": "document.summarize",
            "capability_version": "1.0",
            "provider": {
                "app_id": "document-summarizer",
                "version": "0.1.0",
                "instance_id": "11111111-1111-4111-8111-111111111111"
            },
            "parameters": {},
            "status": "completed",
            "updated_at": "2026-08-30T12:00:00+00:00",
            "outputs": [{
                "artifact_id": "33333333-3333-4333-8333-333333333333",
                "media_type": "application/vnd.local-connect.document-summary+json",
                "display_name": "summary.json",
                "byte_size": 25,
                "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            }]
        }))
        .expect("deserialize durable generic result");
        assert_eq!(
            result.job_id.as_deref(),
            Some("22222222-2222-4222-8222-222222222222")
        );
        assert_eq!(result.outputs[0].display_name, "summary.json");

        let active: ConnectInvocationResult = serde_json::from_value(json!({
            "protocol_version": 2,
            "job_id": "22222222-2222-4222-8222-222222222222",
            "provider": {
                "app_id": "document-summarizer",
                "version": "0.1.0",
                "instance_id": "11111111-1111-4111-8111-111111111111"
            },
            "capability": {"id": "document.summarize", "version": "1.0"},
            "status": "requested",
            "outputs": [],
            "dispatch_state": "waiting",
            "queue_ahead": 1,
            "next_attempt_at": "2026-09-09T12:00:02+00:00",
            "dispatch_error": {
                "code": "PROVIDER_BUSY",
                "message": "Another job is running."
            }
        }))
        .expect("deserialize active queue result");
        assert_eq!(active.dispatch_state.as_deref(), Some("waiting"));
        assert_eq!(active.queue_ahead, Some(1));

        let pump: ConnectQueuePump = serde_json::from_value(json!({
            "items": [{
                "job_id": "22222222-2222-4222-8222-222222222222",
                "job_status": "requested",
                "dispatch_state": "waiting",
                "outcome": "deferred"
            }],
            "next_wake_unix_ms": 1_788_955_202_000_u64
        }))
        .expect("deserialize queue pump result");
        assert_eq!(pump.items[0].outcome, "deferred");
        assert_eq!(pump.next_wake_unix_ms, Some(1_788_955_202_000));

        let view: ConnectOutputView = serde_json::from_value(json!({
            "job_id": "22222222-2222-4222-8222-222222222222",
            "output": {
                "artifact_id": "33333333-3333-4333-8333-333333333333",
                "media_type": "text/plain",
                "display_name": "translation.txt",
                "byte_size": 7,
                "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            },
            "presentation": {"kind": "text", "text": "bonjour"}
        }))
        .expect("deserialize trusted output presentation");
        assert_eq!(
            view.presentation,
            ConnectOutputPresentation::Text {
                text: "bonjour".into()
            }
        );
    }

    #[test]
    fn protocol_v1_gmail_authorization_result_is_typed() {
        let result: GmailAuthorization = serde_json::from_value(json!({
            "baseline_initialized": true,
            "connected": true
        }))
        .expect("deserialize Gmail authorization result");

        assert_eq!(
            result,
            GmailAuthorization {
                baseline_initialized: true,
                connected: true,
                mailbox_operation_revision: 0,
            }
        );
    }

    #[test]
    fn protocol_v1_mail_account_contract_is_typed_and_secret_free() {
        let accounts: MailAccounts = serde_json::from_value(json!({
            "providers": [{
                "provider": "gmail",
                "display_name": "Gmail",
                "connection_available": true,
                "connection_method": "browser_oauth",
                "multiple_accounts": true
            }],
            "accounts": [{
                "provider": "gmail",
                "account_id": "gmail-default",
                "display_name": "Gmail",
                "address": "owner@example.com",
                "connected": true,
                "active": true,
                "last_check": "2026-09-01T12:00:00+00:00"
            }]
        }))
        .expect("deserialize generic email account catalog");

        assert_eq!(
            accounts.accounts[0].address.as_deref(),
            Some("owner@example.com")
        );
        assert!(accounts.accounts[0].active);
        assert_eq!(accounts.providers[0].provider, "gmail");

        let result: MailAccountResult = serde_json::from_value(json!({
            "account": accounts.accounts[0],
            "baseline_initialized": false
        }))
        .expect("deserialize email account mutation result");
        assert_eq!(result.baseline_initialized, Some(false));
        let encoded = serde_json::to_string(&result).expect("serialize account result");
        assert!(!encoded.contains("token"));
    }

    #[test]
    fn health_contract_requires_label_watch_configuration_state() {
        let health_json = json!({
            "database": {"ok": true, "initialized": true},
            "gmail": {
                "credentials_configured": true,
                "connected": false,
                "label_watch_configured": true
            },
            "last_check": null,
            "local_model": {
                "authentication_required": false,
                "detail": "ready",
                "endpoint": "http://127.0.0.1:1234/v1",
                "model": "local-model",
                "ok": true,
                "token_configured": false
            },
            "mail": {"providers": [], "accounts": []},
            "notifications": {
                "delivery": "host",
                "enabled": true,
                "host_delivery_ready": true,
                "ntfy_configured": false
            },
            "production_check_supported": true,
            "watchlist_count": 0
        });
        let configured: HealthStatus =
            serde_json::from_value(health_json.clone()).expect("deserialize watcher health");
        assert!(configured.gmail.label_watch_configured);

        let mut missing = health_json;
        missing["gmail"]
            .as_object_mut()
            .expect("Gmail health object")
            .remove("label_watch_configured");
        assert!(serde_json::from_value::<HealthStatus>(missing).is_err());
    }

    #[test]
    fn gmail_label_contract_is_typed_and_secret_free() {
        let catalog: GmailLabelCatalog = serde_json::from_value(json!({
            "provider": "gmail",
            "account_id": "gmail-default",
            "revision": 3,
            "items": [{
                "label_id": "Label_123",
                "display_name": "Invoices",
                "selected": true,
                "selector_id": "11111111-1111-4111-8111-111111111111"
            }]
        }))
        .expect("deserialize Gmail label catalog");
        assert_eq!(catalog.items[0].label_id, "Label_123");

        let selectors: GmailLabelSelectors = serde_json::from_value(json!({
            "provider": "gmail",
            "account_id": "gmail-default",
            "revision": 3,
            "catalog_state": "unavailable",
            "items": [{
                "selector_id": "11111111-1111-4111-8111-111111111111",
                "label_id": "Label_123",
                "display_name": "Invoices",
                "status": "validation_unavailable",
                "admission_active": false
            }]
        }))
        .expect("deserialize Gmail label selectors");
        assert_eq!(
            selectors.items[0].status,
            GmailLabelSelectorStatus::ValidationUnavailable
        );
        let encoded = serde_json::to_string(&selectors).expect("serialize Gmail label selectors");
        assert!(!encoded.contains("mailbox_identity"));
        assert!(!encoded.contains("token"));

        let admission: InboxAdmission = serde_json::from_value(json!({
            "kind": "gmail_user_label",
            "selector_id": "11111111-1111-4111-8111-111111111111",
            "display_name": "Invoices",
            "admitted_at": "2026-09-19T12:00:00+00:00"
        }))
        .expect("deserialize Inbox admission provenance");
        assert_eq!(admission.kind, InboxAdmissionKind::GmailUserLabel);
        let encoded = serde_json::to_string(&admission).expect("serialize Inbox admission");
        assert!(encoded.contains("gmail_user_label"));
        assert!(!encoded.contains("mailbox_identity"));
        for kind in [
            "vendor_address",
            "vendor_domain",
            "sent_to_vendor",
            "thread_follow",
        ] {
            let admission: InboxAdmission = serde_json::from_value(json!({
                "kind": kind, "selector_id": "thread:fixed", "display_name": "Vendor",
                "admitted_at": "2026-10-11T12:00:00+00:00"
            }))
            .expect("new admission kind round-trip");
            assert_eq!(serde_json::to_value(admission).unwrap()["kind"], kind);
        }
    }

    #[test]
    fn check_result_carries_optional_gmail_recovery_status() {
        let result: CheckResult = serde_json::from_value(json!({
            "active": true,
            "discovered": 2,
            "summarized": 1,
            "fallback_notified": 0,
            "purged": 0,
            "stale_cursor_recovered": true,
            "pending_notifications": 0,
            "recovery_pending": true,
            "recovery_state": "backoff",
            "recovery_failure_code": "gmail_recovery_page_token_invalid",
            "recovery_next_retry_at": "2026-09-20T03:00:00+00:00"
        }))
        .expect("deserialize Gmail recovery status");

        assert_eq!(result.recovery_pending, Some(true));
        assert_eq!(result.reason, None);
        assert_eq!(result.recovery_state.as_deref(), Some("backoff"));
        assert_eq!(
            result.recovery_failure_code.as_deref(),
            Some("gmail_recovery_page_token_invalid")
        );
        assert_eq!(
            result.recovery_next_retry_at.as_deref(),
            Some("2026-09-20T03:00:00+00:00")
        );
        let encoded = serde_json::to_value(result).expect("serialize Gmail recovery status");
        assert_eq!(encoded["recovery_pending"], true);
        assert_eq!(encoded["recovery_state"], "backoff");

        let inactive: CheckResult = serde_json::from_value(json!({
            "active": false,
            "reason": "gmail_label_selectors_inactive",
            "discovered": 0,
            "summarized": 0,
            "fallback_notified": 0,
            "purged": 0,
            "stale_cursor_recovered": false,
            "pending_notifications": 0
        }))
        .expect("deserialize inactive Gmail label reason");
        assert_eq!(
            inactive.reason.as_deref(),
            Some("gmail_label_selectors_inactive")
        );
        let encoded = serde_json::to_value(inactive).expect("serialize inactive reason");
        assert_eq!(encoded["reason"], "gmail_label_selectors_inactive");

        let legacy: CheckResult = serde_json::from_value(json!({
            "active": false,
            "discovered": 0,
            "summarized": 0,
            "fallback_notified": 0,
            "purged": 0,
            "stale_cursor_recovered": false,
            "pending_notifications": 0
        }))
        .expect("deserialize check result without recovery status");
        assert_eq!(legacy.recovery_pending, None);
        assert_eq!(legacy.reason, None);
        let encoded = serde_json::to_value(legacy).expect("serialize legacy check result");
        assert!(encoded.get("recovery_pending").is_none());
        assert!(encoded.get("recovery_state").is_none());
    }

    #[cfg(unix)]
    #[test]
    fn gmail_label_add_forwards_only_scope_label_and_revision() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
printf '%s' "$request" > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"gmail.label_selectors.add","data":{"revision":4,"item":{"selector_id":"11111111-1111-4111-8111-111111111111","label_id":"Label_123","display_name":"Invoices","status":"active","admission_active":true}}}'"#,
                ),
                OsString::from("engine-gmail-label-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );

        let result = engine
            .add_gmail_label_selector(
                "gmail".into(),
                "gmail-default".into(),
                "Label_123".into(),
                3,
            )
            .expect("add Gmail label through engine request");
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured engine request"))
                .expect("decode captured engine request");

        assert_eq!(result.revision, 4);
        assert_eq!(
            request["payload"],
            json!({
                "provider": "gmail",
                "account_id": "gmail-default",
                "label_id": "Label_123",
                "expected_revision": 3
            })
        );
        assert!(request["payload"].get("display_name").is_none());
        assert!(request["payload"].get("mailbox_identity_key").is_none());
    }

    #[cfg(unix)]
    #[test]
    fn mail_server_connection_is_forwarded_through_the_typed_engine_request() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
printf '%s' "$request" > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"mail.accounts.connect","data":{"account":{"provider":"imap","account_id":"imap-test","display_name":"Other mail server","address":"owner@example.com","connected":true,"active":true,"last_check":null},"baseline_initialized":true}}'"#,
                ),
                OsString::from("engine-imap-connection-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );
        let connection = MailServerConnection {
            email_address: "owner@example.com".into(),
            host: "mail.example.com".into(),
            port: 993,
            security: MailServerSecurity::Tls,
            username: "owner".into(),
            password: "private password".into(),
            ca_file: Some("/private/root.pem".into()),
            sent_folder: None,
        };

        let result = engine
            .connect_mail_provider("imap".into(), Some(connection))
            .expect("connect mail server through engine request");
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured engine request"))
                .expect("decode captured engine request");

        assert_eq!(result.account.account_id, "imap-test");
        assert_eq!(
            request["payload"],
            json!({
                "provider": "imap",
                "connection": {
                    "email_address": "owner@example.com",
                    "host": "mail.example.com",
                    "port": 993,
                    "security": "tls",
                    "username": "owner",
                    "password": "private password",
                    "ca_file": "/private/root.pem"
                }
            })
        );

        engine
            .connect_mail_provider("gmail".into(), None)
            .expect("connect OAuth provider without server credentials");
        let oauth_request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured OAuth request"))
                .expect("decode captured OAuth request");
        assert_eq!(oauth_request["payload"], json!({"provider": "gmail"}));
    }

    #[test]
    fn automation_entitlement_status_preserves_true_false_and_defaults_absent() {
        for flag in [Some(true), Some(false), None] {
            let mut value = json!({"state": "active", "active": true});
            if let Some(active) = flag {
                value["automations_active"] = json!(active);
            }
            let status: ConnectEntitlementStatus =
                serde_json::from_value(value).expect("typed entitlement status");
            assert_eq!(status.state, ConnectEntitlementState::Active);
            assert!(status.active);
            let encoded = serde_json::to_value(status).expect("serialize typed status");
            assert_eq!(
                encoded.get("automations_active"),
                Some(&json!(flag.unwrap_or(false)))
            );
        }
    }

    #[test]
    fn protocol_v1_entitlement_status_is_typed_and_claim_free() {
        let status: ConnectEntitlementStatus = serde_json::from_value(json!({
            "state": "expired",
            "active": false
        }))
        .expect("deserialize claim-free entitlement status");

        assert_eq!(
            status,
            ConnectEntitlementStatus {
                state: ConnectEntitlementState::Expired,
                active: false,
                automations_active: false,
            }
        );
    }

    #[test]
    fn protocol_v1_calendar_consent_status_is_typed_and_secret_free() {
        let status: CalendarConsentStatus = serde_json::from_value(json!({
            "account_id": "microsoft365-account",
            "available": false,
            "entitlement_active": true,
            "profile": "proposal",
            "scope": "Calendars.Read.Shared",
            "state": "consent_pending"
        }))
        .expect("deserialize calendar consent status");

        assert_eq!(status.profile, CalendarConsentProfile::Proposal);
        assert_eq!(status.state, CalendarConsentState::ConsentPending);
        assert_eq!(status.scope, "Calendars.Read.Shared");
        let encoded = serde_json::to_string(&status).expect("serialize calendar consent status");
        assert!(!encoded.contains("token"));
        assert!(!encoded.contains("cache"));
    }

    #[cfg(unix)]
    #[test]
    fn calendar_consent_mutation_uses_closed_profile_operation_and_selected_account() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
printf '%s' "$request" > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"calendar.write.connect","data":{"account_id":"microsoft365-account","available":true,"entitlement_active":true,"profile":"write","scope":"Calendars.ReadWrite","state":"ready"}}'"#,
                ),
                OsString::from("engine-calendar-consent-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );

        let status = engine
            .connect_calendar_consent(
                CalendarConsentProfile::Write,
                "microsoft365".into(),
                "microsoft365-account".into(),
            )
            .expect("connect calendar consent through engine request");
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured engine request"))
                .expect("decode captured engine request");

        assert!(status.available);
        assert_eq!(request["operation"], "calendar.write.connect");
        assert_eq!(
            request["payload"],
            json!({"provider": "microsoft365", "account_id": "microsoft365-account"})
        );
    }

    #[cfg(unix)]
    #[test]
    fn calendar_decision_bridge_forwards_exact_durable_identity() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
printf '%s' "$request" > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"calendar.automation.decide","data":{"run_id":"77d9c691-1c91-4e23-8f03-92973e12c385","state":"completed","state_version":8,"failure_code":null,"graph_event_id":"immutable-event-id"}}'"#,
                ),
                OsString::from("engine-calendar-decision-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );

        let result = engine
            .decide_calendar_proposal(
                "message-1".into(),
                "77d9c691-1c91-4e23-8f03-92973e12c385".into(),
                7,
                2,
                "a".repeat(64),
                "confirm".into(),
            )
            .expect("decide calendar proposal through engine request");
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured engine request"))
                .expect("decode captured engine request");

        assert_eq!(result.state, "completed");
        assert_eq!(result.graph_event_id.as_deref(), Some("immutable-event-id"));
        assert_eq!(
            request["payload"],
            json!({
                "decision": "confirm",
                "message_id": "message-1",
                "proposal_sha256": "a".repeat(64),
                "proposal_version": 2,
                "run_id": "77d9c691-1c91-4e23-8f03-92973e12c385",
                "state_version": 7
            })
        );
    }

    #[cfg(unix)]
    #[test]
    fn coi_rule_bridges_forward_exact_versions_and_definitions() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let response_path = directory.path().join("response.json");
        let definition = json!({"subject": "opaque canonical definition"});
        let summary = json!({"rule_id":"rule-a", "version":7, "enabled":false,
            "system":false, "valid":true, "name":"COI", "invalid_reason":null,
            "created_at":"now", "updated_at":"now"});
        let rule = json!({"summary":summary,"definition":definition});
        for operation in [
            "connect.catalog",
            "automation.rules.list",
            "automation.rules.get",
            "automation.rules.prepare",
            "automation.rules.put_watched",
            "automation.rules.set_enabled",
            "automation.rules.delete",
        ] {
            let data = match operation {
                "connect.catalog" => json!({"items":[],"diagnostic":null}),
                "automation.rules.list" => json!({"revision":8,"rules":[summary]}),
                "automation.rules.prepare" => json!({"definition":definition}),
                "automation.rules.delete" => json!({"rule_id":"rule-a","version":8,"deleted":true}),
                _ => json!({"rule":rule}),
            };
            fs::write(
                &response_path,
                serde_json::to_vec(
                    &json!({"protocol":1,"ok":true,"operation":operation,"data":data}),
                )
                .unwrap(),
            )
            .unwrap();
            let engine = Engine::with_command(
                "sh",
                vec![
                    OsString::from("-c"),
                    OsString::from("cat > \"$1\"; cat \"$2\""),
                    OsString::from("coi-bridge-test"),
                    request_path.as_os_str().into(),
                    response_path.as_os_str().into(),
                ],
                PathBuf::from("unused.toml"),
            );
            let expected = match operation {
                "connect.catalog" => {
                    assert!(engine.connect_catalog().unwrap().items.is_empty());
                    json!({})
                }
                "automation.rules.list" => {
                    assert_eq!(engine.list_automation_rules().unwrap().revision, 8);
                    json!({})
                }
                "automation.rules.get" => {
                    assert_eq!(
                        engine
                            .get_automation_rule("rule-a".into())
                            .unwrap()
                            .rule
                            .summary
                            .version,
                        7
                    );
                    json!({"rule_id":"rule-a"})
                }
                "automation.rules.prepare" => {
                    assert_eq!(
                        engine
                            .prepare_automation_rule(definition.clone())
                            .unwrap()
                            .definition,
                        definition
                    );
                    json!({"definition":definition})
                }
                "automation.rules.put_watched" => {
                    assert_eq!(
                        engine
                            .put_automation_rule(definition.clone(), Some("rule-a".into()), Some(7))
                            .unwrap()
                            .rule
                            .summary
                            .version,
                        7
                    );
                    json!({"definition":definition,"rule_id":"rule-a","expected_version":7})
                }
                "automation.rules.set_enabled" => {
                    assert!(
                        !engine
                            .set_automation_rule_enabled("rule-a".into(), 7, false)
                            .unwrap()
                            .rule
                            .summary
                            .enabled
                    );
                    json!({"rule_id":"rule-a","expected_version":7,"enabled":false})
                }
                "automation.rules.delete" => {
                    assert_eq!(
                        engine.delete_automation_rule("rule-a".into(), 7).unwrap(),
                        AutomationRuleDeleted {
                            rule_id: "rule-a".into(),
                            version: 8,
                            deleted: true
                        }
                    );
                    json!({"rule_id":"rule-a","expected_version":7})
                }
                _ => unreachable!(),
            };
            let request: Value = serde_json::from_slice(&fs::read(&request_path).unwrap()).unwrap();
            assert_eq!(request["operation"], operation);
            assert_eq!(request["payload"], expected);
            if operation == "automation.rules.put_watched" {
                engine
                    .put_automation_rule(definition.clone(), None, None)
                    .unwrap();
                let request: Value =
                    serde_json::from_slice(&fs::read(&request_path).unwrap()).unwrap();
                assert_eq!(request["payload"], json!({"definition":definition}));
            }
        }
    }

    #[cfg(unix)]
    #[test]
    fn rule_detail_transport_preserves_frozen_selection() {
        let directory = tempfile::tempdir().unwrap();
        let path = directory.path().join("response.json");
        let definition = json!({"action": {"parameters": {}}});
        let summary = json!({"rule_id":"saved", "version":7, "enabled":false,
            "system":false, "valid":true, "name":"Saved", "invalid_reason":null,
            "created_at":"now", "updated_at":"now"});
        let snapshot = json!({"acknowledged_manifest_features":["fixed-parameters-v1"],
            "capability":{"parameters":[
                {"name":"off", "value_type":"boolean", "fixed_value":false},
                {"name":"zero", "value_type":"integer", "fixed_value":0},
                {"name":"empty", "value_type":"string", "fixed_value":""}]}});
        for selection in [snapshot, Value::Null] {
            for operation in [
                "automation.rules.get",
                "automation.rules.put_watched",
                "automation.rules.set_enabled",
            ] {
                let rule =
                    json!({"summary":summary, "definition":definition, "selection":selection});
                fs::write(
                    &path,
                    serde_json::to_vec(&json!({"protocol":1, "ok":true,
                    "operation":operation, "data":{"rule":rule}}))
                    .unwrap(),
                )
                .unwrap();
                let engine = Engine::with_command(
                    "sh",
                    vec![
                        OsString::from("-c"),
                        OsString::from("cat >/dev/null; cat \"$1\""),
                        OsString::from("fixture"),
                        path.as_os_str().to_owned(),
                    ],
                    PathBuf::from("unused.toml"),
                );
                let result = match operation {
                    "automation.rules.get" => engine.get_automation_rule("saved".into()),
                    "automation.rules.put_watched" => engine.put_automation_rule(
                        definition.clone(),
                        Some("saved".into()),
                        Some(7),
                    ),
                    _ => engine.set_automation_rule_enabled("saved".into(), 7, false),
                }
                .unwrap();
                assert_eq!(serde_json::to_value(result.rule).unwrap(), rule);
            }
        }
    }

    #[test]
    fn coi_rule_bridge_rejects_partial_edit_identity_before_dispatch() {
        let engine = Engine::with_command("must-not-execute", vec![], PathBuf::from("unused.toml"));
        for (rule_id, version) in [(Some("rule-a".into()), None), (None, Some(7))] {
            assert_eq!(
                engine
                    .put_automation_rule(json!({}), rule_id, version)
                    .unwrap_err()
                    .code,
                "invalid_request"
            );
        }
    }

    #[cfg(unix)]
    #[test]
    fn automation_decision_bridge_forwards_exact_prepared_identity() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
printf '%s' "$request" > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"automation.fire.decide","data":{"fire_id":"11111111-1111-4111-8111-111111111111","state":"pending_dispatch","state_version":5}}'"#,
                ),
                OsString::from("engine-automation-decision-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );

        let result = engine
            .decide_automation_fire(
                "11111111-1111-4111-8111-111111111111".into(),
                4,
                "a".repeat(64),
                "confirmed".into(),
            )
            .expect("decide automation fire through engine request");
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured engine request"))
                .expect("decode captured engine request");

        assert_eq!(result.state, "pending_dispatch");
        assert_eq!(result.state_version, 5);
        assert_eq!(request["operation"], "automation.fire.decide");
        assert_eq!(
            request["payload"],
            json!({
                "fire_id": "11111111-1111-4111-8111-111111111111",
                "expected_version": 4,
                "prepared_identity_sha256": "a".repeat(64),
                "decision": "confirmed",
            })
        );
    }

    #[cfg(unix)]
    #[test]
    fn calendar_consent_bridge_rejects_mismatched_engine_identity() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
printf '%s\n' '{"protocol":1,"ok":true,"operation":"calendar.read.status","data":{"account_id":"other-account","available":true,"entitlement_active":true,"profile":"read","scope":"Calendars.Read","state":"ready"}}'"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        );

        let error = engine
            .calendar_consent_status(
                CalendarConsentProfile::Read,
                "microsoft365".into(),
                "microsoft365-account".into(),
            )
            .expect_err("mismatched calendar consent status must fail closed");

        assert_eq!(error.code, "engine_protocol_error");
    }

    #[test]
    fn protocol_v1_settings_without_editability_default_to_read_only() {
        let settings: EngineSettings = serde_json::from_value(json!({
            "local_model": {
                "endpoint": "http://127.0.0.1:8080/v1",
                "model": "local-model"
            },
            "notifications_enabled": true,
            "poll_interval_minutes": 120,
            "polling_supported": true,
            "retention_days": 180
        }))
        .expect("deserialize settings from an older protocol-v1 engine");

        assert!(!settings.local_model.editable);
    }

    #[cfg(unix)]
    #[test]
    fn admission_snapshot_returns_settings_and_exact_safe_token() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
case "$request" in
  *'"operation":"config.admission.snapshot"'*)
    printf '%s\n' '{"protocol":1,"ok":true,"operation":"config.admission.snapshot","data":{"settings":{"local_model":{"editable":true,"endpoint":"http://127.0.0.1:8080/v1","model":"local-model"},"notifications_enabled":true,"poll_interval_minutes":120,"polling_supported":true,"retention_days":180},"token":{"version":1,"revision":"sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","identity":"sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}}}'
    ;;
  *) exit 2 ;;
esac"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        );

        let snapshot = engine
            .admission_snapshot()
            .expect("atomic admission snapshot must deserialize");

        assert_eq!(snapshot.settings.poll_interval_minutes, 120);
        assert_eq!(snapshot.token.version, 1);
        assert_eq!(
            snapshot.token.revision,
            "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        );
        assert_eq!(
            snapshot.token.identity,
            "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        );
    }

    #[cfg(unix)]
    #[test]
    #[ignore = "requires an isolated packaged deployment proof environment"]
    fn packaged_deployment_refusal_is_definitive() {
        let binary = std::env::var("EOM_TEST_REFUSAL_ENGINE")
            .expect("proof must select its retained native engine");
        let config = std::env::var("EOM_TEST_REFUSAL_CONFIG")
            .expect("proof must select its isolated config");
        let engine = Engine::with_command(binary, vec![], PathBuf::from(config));
        let error = engine.health().expect_err("read must refuse deployment");
        assert_eq!(error.code, "deployment_refused");
        let error = engine
            .initialize_config(
                "UTC".into(),
                "http://127.0.0.1:9/v1".into(),
                "public-proof".into(),
                "0123456789abcdef0123456789abcdef".into(),
            )
            .expect_err("initialization must refuse before any effect");
        assert_eq!(error.code, "deployment_refused");
        assert_eq!(
            error.config_initialization_failure_class(),
            ConfigInitializationFailureClass::Definitive
        );
    }

    #[cfg(unix)]
    #[test]
    fn config_initialize_lost_reply_is_structured_as_outcome_unknown() {
        let engine = Engine::with_command(
            "sh",
            vec![OsString::from("-c"), OsString::from("cat >/dev/null")],
            PathBuf::from("unused.toml"),
        );

        let error = engine
            .initialize_config(
                "UTC".into(),
                "http://127.0.0.1:8080/v1".into(),
                "local-model".into(),
                "0123456789abcdef0123456789abcdef".into(),
            )
            .expect_err("missing post-dispatch reply has an unknown outcome");

        assert_eq!(error.code, "outcome_unknown");
        assert_eq!(
            error.config_initialization_failure_class(),
            ConfigInitializationFailureClass::OutcomeUnknown
        );
    }

    #[cfg(unix)]
    #[test]
    fn config_initialize_preserves_structured_conflict_response() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
printf '%s\n' '{"protocol":1,"ok":false,"operation":"config.initialize","error":{"code":"conflict","message":"Configuration already exists"}}'"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        );

        let error = engine
            .initialize_config(
                "UTC".into(),
                "http://127.0.0.1:8080/v1".into(),
                "local-model".into(),
                "0123456789abcdef0123456789abcdef".into(),
            )
            .expect_err("engine conflict is definitive");

        assert_eq!(error.code, "conflict");
        assert_eq!(
            error.config_initialization_failure_class(),
            ConfigInitializationFailureClass::Definitive
        );
    }

    #[cfg(unix)]
    #[test]
    fn admission_compare_false_fails_closed() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
printf '%s\n' '{"protocol":1,"ok":true,"operation":"config.admission.compare","data":{"current":false}}'"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        );
        let token = AdmissionToken {
            version: 1,
            revision: "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                .into(),
            identity: "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
                .into(),
        };

        let error = engine
            .compare_admission(&token)
            .expect_err("a stale comparison must fail closed");

        assert_eq!(error.code, "configuration_admission_changed");
    }

    #[cfg(unix)]
    #[test]
    fn required_worker_request_carries_exact_admission_token() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"notifications.count_under_host_lock","data":{"count":0}}'"#,
                ),
                OsString::from("admission-token-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );
        let token = AdmissionToken {
            version: 1,
            revision: "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                .into(),
            identity: "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
                .into(),
        };
        engine.install_admission_binding(AdmissionLease::new(), token.clone(), Arc::new(|_, _| {}));

        assert_eq!(
            engine
                .pending_notification_count_under_host_lock()
                .expect("guarded worker request succeeds"),
            0
        );
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured engine request"))
                .expect("parse captured engine request");

        assert_eq!(
            request["admission_token"],
            serde_json::to_value(token).unwrap()
        );
    }

    #[cfg(unix)]
    #[test]
    fn delayed_same_token_cleanup_does_not_clear_new_binding() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let request_path = directory.path().join("request.json");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat > "$1"
printf '%s\n' '{"protocol":1,"ok":true,"operation":"notifications.count_under_host_lock","data":{"count":0}}'"#,
                ),
                OsString::from("admission-binding-aba-probe"),
                request_path.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );
        let token = AdmissionToken {
            version: 1,
            revision: "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
                .into(),
            identity: "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
                .into(),
        };
        let old_lease = AdmissionLease::new();
        let replacement_lease = AdmissionLease::new();
        engine.install_admission_binding(old_lease.clone(), token.clone(), Arc::new(|_, _| {}));
        engine.install_admission_binding(replacement_lease, token.clone(), Arc::new(|_, _| {}));

        engine.clear_admission_binding(&old_lease);
        assert_eq!(
            engine
                .pending_notification_count_under_host_lock()
                .expect("replacement generation remains bound"),
            0
        );
        let request: Value =
            serde_json::from_slice(&fs::read(&request_path).expect("read captured request"))
                .expect("parse captured request");
        assert_eq!(
            request["admission_token"],
            serde_json::to_value(token).unwrap()
        );
    }

    #[cfg(unix)]
    #[test]
    fn config_initialize_has_a_bounded_default_deadline() {
        let engine = Engine::with_command("unused", Vec::new(), PathBuf::from("unused.toml"));

        assert_eq!(
            engine.config_initialization_timeout(),
            CONFIG_INITIALIZATION_REQUEST_TIMEOUT
        );
    }

    #[cfg(unix)]
    #[test]
    fn config_initialize_timeout_is_outcome_unknown() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
sleep 2"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        )
        .with_request_timeout(Duration::from_millis(100));
        let started = Instant::now();

        let error = engine
            .initialize_config(
                "UTC".into(),
                "http://127.0.0.1:8080/v1".into(),
                "local-model".into(),
                "0123456789abcdef0123456789abcdef".into(),
            )
            .expect_err("stalled initialization must time out");

        assert_eq!(error.code, "outcome_unknown");
        assert!(started.elapsed() < Duration::from_secs(1));
    }

    #[cfg(unix)]
    #[test]
    fn guarded_request_reports_admission_error_with_its_exact_token() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"cat >/dev/null
printf '%s\n' '{"protocol":1,"ok":false,"operation":"connect.queue.pump","error":{"code":"conflict","message":"Configuration admission snapshot changed"}}'"#,
                ),
            ],
            PathBuf::from("unused.toml"),
        );
        let token = AdmissionToken {
            version: 1,
            revision: "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
                .into(),
            identity: "sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
                .into(),
        };
        let (observed_sender, observed_receiver) = mpsc::channel();
        engine.install_admission_binding(
            AdmissionLease::new(),
            token.clone(),
            Arc::new(move |observed_token, error| {
                observed_sender
                    .send((observed_token.clone(), error.code.clone()))
                    .expect("record admission error");
            }),
        );

        assert_eq!(
            engine
                .pump_connect_queue()
                .expect_err("stale guarded request must fail")
                .code,
            "conflict"
        );
        assert_eq!(
            observed_receiver
                .recv_timeout(Duration::from_secs(1))
                .expect("admission observer called"),
            (token, "conflict".into())
        );
    }

    #[cfg(unix)]
    #[test]
    fn bounded_settings_request_terminates_a_stalled_engine() {
        let engine = Engine::with_command(
            "sh",
            vec![OsString::from("-c"), OsString::from("exec sleep 5")],
            PathBuf::from("unused.toml"),
        );
        let started = Instant::now();

        let error = engine
            .settings_with_timeout(Duration::from_millis(20))
            .expect_err("stalled settings request must time out");

        assert_eq!(error.code, "engine_timeout");
        assert!(started.elapsed() < Duration::from_secs(1));
    }

    #[test]
    fn bounded_check_times_out_while_mailbox_coordinator_is_busy() {
        let engine = Engine::with_command(
            "unused-engine-command",
            Vec::new(),
            PathBuf::from("unused.toml"),
        );
        let _active = engine
            .mailbox_operation_gate
            .lock()
            .expect("hold mailbox coordinator");

        let error = engine
            .with_request_timeout(Duration::from_millis(10))
            .check()
            .expect_err("bounded check must not wait indefinitely for the mailbox coordinator");

        assert_eq!(error.code, "engine_timeout");
    }

    #[cfg(unix)]
    #[test]
    fn bounded_engine_terminates_a_stalled_scheduled_operation() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let descendant_pid_file = directory.path().join("descendant.pid");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from("sleep 30 & echo $! > \"$1\"; wait"),
                OsString::from("engine-timeout-probe"),
                descendant_pid_file.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        )
        .with_request_timeout(Duration::from_millis(500));

        assert_eq!(
            engine
                .check()
                .expect_err("stalled check must time out")
                .code,
            "engine_timeout"
        );
        let descendant_pid: i32 = fs::read_to_string(descendant_pid_file)
            .expect("read descendant pid")
            .trim()
            .parse()
            .expect("parse descendant pid");
        for _ in 0..100 {
            if unsafe { libc::kill(descendant_pid, 0) } != 0 {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("timed-out engine descendant {descendant_pid} is still running");
    }

    #[cfg(windows)]
    fn windows_process_is_running(process_id: u32) -> bool {
        // SAFETY: OpenProcess receives a PID produced by the test child, and
        // the returned owned handle is closed before this helper returns.
        let raw_handle = unsafe { OpenProcess(PROCESS_SYNCHRONIZE, 0, process_id) };
        if raw_handle.is_null() {
            return false;
        }
        // SAFETY: OpenProcess returned a non-null, newly owned handle.
        let handle = unsafe { OwnedHandle::from_raw_handle(raw_handle) };
        // SAFETY: the process handle remains live for this nonblocking wait.
        unsafe { WaitForSingleObject(handle.as_raw_handle(), 0) == WAIT_TIMEOUT }
    }

    #[cfg(windows)]
    #[test]
    fn windows_job_terminates_immediate_descendant_on_timeout() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let script_path = directory.path().join("process-tree-probe.ps1");
        let descendant_pid_file = directory.path().join("descendant.pid");
        fs::write(
            &script_path,
            r#"
$descendant = Start-Process -PassThru -WindowStyle Hidden -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-NonInteractive", "-Command", "Start-Sleep -Seconds 30")
Set-Content -LiteralPath $args[0] -Value $descendant.Id
Wait-Process -Id $descendant.Id
"#,
        )
        .expect("write process-tree probe");
        let engine = Engine::with_command(
            "powershell.exe",
            vec![
                OsString::from("-NoProfile"),
                OsString::from("-NonInteractive"),
                OsString::from("-ExecutionPolicy"),
                OsString::from("Bypass"),
                OsString::from("-File"),
                script_path.as_os_str().to_owned(),
                descendant_pid_file.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        )
        .with_request_timeout(WINDOWS_PROCESS_PROBE_TIMEOUT);

        assert_eq!(
            engine
                .check()
                .expect_err("stalled check must time out")
                .code,
            "engine_timeout"
        );
        let descendant_pid: u32 = fs::read_to_string(descendant_pid_file)
            .expect("read descendant pid")
            .trim()
            .parse()
            .expect("parse descendant pid");
        for _ in 0..100 {
            if !windows_process_is_running(descendant_pid) {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("timed-out Windows engine descendant {descendant_pid} is still running");
    }

    #[cfg(windows)]
    #[test]
    fn windows_job_releases_descendant_after_successful_request() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let script_path = directory.path().join("successful-process-tree-probe.ps1");
        let descendant_pid_file = directory.path().join("descendant.pid");
        fs::write(
            &script_path,
            r#"
$null = [Console]::In.ReadToEnd()
$descendant = Start-Process -PassThru -WindowStyle Hidden -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-NonInteractive", "-Command", "Start-Sleep -Seconds 30")
Set-Content -LiteralPath $args[0] -Value $descendant.Id
[Console]::Out.WriteLine('{"protocol":1,"ok":true,"operation":"watcher.check","data":{"active":false,"discovered":0,"summarized":0,"fallback_notified":0,"purged":0,"stale_cursor_recovered":false,"pending_notifications":0}}')
"#,
        )
        .expect("write successful process-tree probe");
        let engine = Engine::with_command(
            "powershell.exe",
            vec![
                OsString::from("-NoProfile"),
                OsString::from("-NonInteractive"),
                OsString::from("-ExecutionPolicy"),
                OsString::from("Bypass"),
                OsString::from("-File"),
                script_path.as_os_str().to_owned(),
                descendant_pid_file.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        )
        .with_request_timeout(WINDOWS_PROCESS_PROBE_TIMEOUT);

        let result = engine.check().expect("probe request must succeed");
        assert!(!result.active);
        let descendant_pid: u32 = fs::read_to_string(descendant_pid_file)
            .expect("read descendant pid")
            .trim()
            .parse()
            .expect("parse descendant pid");
        let _cleanup = WindowsTestProcess(descendant_pid);
        assert!(
            windows_process_is_running(descendant_pid),
            "successful request must not terminate descendant {descendant_pid}"
        );
    }

    #[cfg(unix)]
    #[test]
    fn gmail_authorization_serializes_watcher_checks() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let authorization_started = directory.path().join("authorization-started");
        let check_started = directory.path().join("check-started");
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
case "$request" in
  *gmail.authorize*)
    : > "$1"
    sleep 0.2
    printf '%s\n' '{"protocol":1,"ok":true,"operation":"gmail.authorize","data":{"baseline_initialized":true,"connected":true}}'
    ;;
  *)
    : > "$2"
    printf '%s\n' '{"protocol":1,"ok":true,"operation":"watcher.check","data":{"active":true,"discovered":0,"summarized":0,"fallback_notified":0,"purged":0,"stale_cursor_recovered":false,"pending_notifications":0}}'
    ;;
esac"#,
                ),
                OsString::from("engine-gmail-gate-probe"),
                authorization_started.as_os_str().to_owned(),
                check_started.as_os_str().to_owned(),
            ],
            PathBuf::from("unused.toml"),
        );

        let authorization_engine = engine.clone();
        let authorization = std::thread::spawn(move || authorization_engine.authorize_gmail());
        for _ in 0..100 {
            if authorization_started.exists() {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(
            authorization_started.exists(),
            "authorization probe did not start"
        );

        let check_engine = engine.clone();
        let check = std::thread::spawn(move || check_engine.check());
        std::thread::sleep(Duration::from_millis(50));
        assert!(
            !check_started.exists(),
            "watcher check started before authorization completed"
        );

        assert!(
            authorization
                .join()
                .expect("authorization thread")
                .expect("authorization result")
                .connected
        );
        assert!(
            check
                .join()
                .expect("check thread")
                .expect("check result")
                .active
        );
        assert!(check_started.exists());
    }

    #[cfg(unix)]
    #[test]
    fn mailbox_account_mutations_advance_stamped_check_revision() {
        let engine = Engine::with_command(
            "sh",
            vec![
                OsString::from("-c"),
                OsString::from(
                    r#"request=$(cat)
case "$request" in
  *watcher.check*)
    printf '%s\n' '{"protocol":1,"ok":false,"operation":"watcher.check","error":{"code":"gmail_authorization_rejected","message":"private provider detail","retryable":false}}'
    ;;
  *gmail.authorize*)
    printf '%s\n' '{"protocol":1,"ok":true,"operation":"gmail.authorize","data":{"baseline_initialized":true,"connected":true}}'
    ;;
  *mail.accounts.list*)
    printf '%s\n' '{"protocol":1,"ok":true,"operation":"mail.accounts.list","data":{"providers":[],"accounts":[]}}'
    ;;
  *mail.accounts.connect*) operation=mail.accounts.connect ;;
  *mail.accounts.reconnect*account_id*fail*)
    printf '%s\n' '{"protocol":1,"ok":false,"operation":"mail.accounts.reconnect","error":{"code":"gmail_authorization_rejected","message":"safe reconnect failure","retryable":false}}'
    ;;
  *mail.accounts.reconnect*) operation=mail.accounts.reconnect ;;
  *mail.accounts.disconnect*) operation=mail.accounts.disconnect ;;
  *mail.accounts.activate*) operation=mail.accounts.activate ;;
esac
if [ -n "$operation" ]; then
  printf '%s\n' "{\"protocol\":1,\"ok\":true,\"operation\":\"$operation\",\"data\":{\"account\":{\"provider\":\"gmail\",\"account_id\":\"gmail-default\",\"display_name\":\"Gmail\",\"address\":\"owner@example.com\",\"connected\":true,\"active\":true,\"last_check\":null},\"baseline_initialized\":false}}"
fi"#,
                ),
                OsString::from("engine-mailbox-revision-probe"),
            ],
            PathBuf::from("unused.toml"),
        );

        let initial_failure = engine
            .check_with_mailbox_revision()
            .expect_err("initial scheduled failure");
        assert_eq!(initial_failure.mailbox_operation_revision, Some(0));
        assert_eq!(
            engine
                .mail_accounts()
                .expect("startup account catalog establishes revision zero")
                .mailbox_operation_revision,
            0
        );

        assert_eq!(
            engine
                .connect_mail_provider("gmail".into(), None)
                .expect("connect account")
                .mailbox_operation_revision,
            1
        );
        let failed_reconnect = engine
            .reconnect_mail_account("gmail".into(), "fail".into(), None)
            .expect_err("failed reconnect");
        assert_eq!(failed_reconnect.code, "gmail_authorization_rejected");
        assert_eq!(failed_reconnect.retryable, Some(false));
        assert_eq!(failed_reconnect.mailbox_operation_revision, Some(2));
        assert_eq!(
            engine
                .mail_accounts()
                .expect("failed mutation consumes its account revision")
                .mailbox_operation_revision,
            2
        );
        assert_eq!(
            engine
                .reconnect_mail_account("gmail".into(), "gmail-default".into(), None)
                .expect("reconnect account")
                .mailbox_operation_revision,
            3
        );
        assert_eq!(
            engine
                .disconnect_mail_account("gmail".into(), "gmail-default".into())
                .expect("disconnect account")
                .mailbox_operation_revision,
            4
        );
        assert_eq!(
            engine
                .activate_mail_account("gmail".into(), "gmail-default".into())
                .expect("activate account")
                .mailbox_operation_revision,
            5
        );
        assert_eq!(
            engine
                .authorize_gmail()
                .expect("authorize Gmail")
                .mailbox_operation_revision,
            6
        );
        assert_eq!(
            engine
                .mail_accounts()
                .expect("read stamped account catalog")
                .mailbox_operation_revision,
            6
        );

        let current_failure = engine
            .check_with_mailbox_revision()
            .expect_err("current scheduled failure");
        assert_eq!(current_failure.mailbox_operation_revision, Some(6));
        assert_eq!(current_failure.code, "gmail_authorization_rejected");
        assert_eq!(current_failure.retryable, Some(false));
    }

    #[test]
    fn mailbox_mutation_error_after_partial_effect_consumes_and_stamps_revision() {
        let engine = Engine::with_command("unused", Vec::new(), PathBuf::from("unused.toml"));
        let effect_ran = AtomicBool::new(false);

        let error = engine
            .complete_mailbox_mutation::<GmailAuthorization>(
                || {
                    effect_ran.store(true, Ordering::SeqCst);
                    Err(EngineError {
                        code: "gmail_authorization_rejected".into(),
                        message: "safe reconnect failure".into(),
                        retryable: Some(false),
                        mailbox_operation_revision: None,
                    })
                },
                |result, revision| result.mailbox_operation_revision = revision,
            )
            .expect_err("partial mutation must return its typed error");

        assert!(effect_ran.load(Ordering::SeqCst));
        assert_eq!(error.mailbox_operation_revision, Some(1));
        assert_eq!(
            serde_json::to_value(&error).expect("serialize typed mutation error"),
            json!({
                "code": "gmail_authorization_rejected",
                "message": "safe reconnect failure",
                "retryable": false,
                "mailbox_operation_revision": 1,
            })
        );
        assert_eq!(
            engine
                .mailbox_operation_gate
                .lock()
                .expect("mailbox state")
                .revision,
            1
        );
    }

    #[test]
    fn concurrent_mailbox_mutation_attempts_consume_distinct_revisions() {
        let engine = Engine::with_command("unused", Vec::new(), PathBuf::from("unused.toml"));
        let start = Arc::new(std::sync::Barrier::new(3));
        let mut attempts = Vec::new();
        for succeeds in [true, false] {
            let engine = engine.clone();
            let start = Arc::clone(&start);
            attempts.push(std::thread::spawn(move || {
                start.wait();
                engine.complete_mailbox_mutation(
                    || {
                        if succeeds {
                            Ok(0_u64)
                        } else {
                            Err(EngineError::host("host_error", "mutation failed"))
                        }
                    },
                    |result, revision| *result = revision,
                )
            }));
        }
        start.wait();

        let mut revisions = attempts
            .into_iter()
            .map(|attempt| match attempt.join().expect("mutation thread") {
                Ok(revision) => revision,
                Err(error) => error
                    .mailbox_operation_revision
                    .expect("failed mutation revision"),
            })
            .collect::<Vec<_>>();
        revisions.sort_unstable();
        assert_eq!(revisions, [1, 2]);
    }

    #[test]
    fn mailbox_mutation_revision_overflow_rejects_before_operation() {
        let engine = Engine::with_command("unused", Vec::new(), PathBuf::from("unused.toml"));
        engine
            .mailbox_operation_gate
            .lock()
            .expect("mailbox state")
            .revision = u64::MAX;
        let effect_ran = AtomicBool::new(false);

        let error = engine
            .complete_mailbox_mutation(
                || {
                    effect_ran.store(true, Ordering::SeqCst);
                    Ok(0_u64)
                },
                |result, revision| *result = revision,
            )
            .expect_err("revision exhaustion must fail closed");

        assert_eq!(error.code, "host_error");
        assert_eq!(error.mailbox_operation_revision, None);
        assert!(!effect_ran.load(Ordering::SeqCst));
    }

    fn real_engine(config_path: PathBuf) -> Engine {
        let project_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .expect("repository root");
        let process_root = config_path
            .ancestors()
            .skip(1)
            .find(|candidate| candidate.exists())
            .expect("test configuration has an existing ancestor")
            .join("isolated-process-environment");
        Engine::with_command(
            "uv",
            vec![
                OsString::from("run"),
                OsString::from("--project"),
                project_root.as_os_str().to_owned(),
                OsString::from("eom-mail-engine"),
            ],
            config_path,
        )
        .with_test_environment("HOME", process_root.join("home"))
        .with_test_environment("XDG_CONFIG_HOME", process_root.join("xdg-config"))
        .with_test_environment("LOCALAPPDATA", process_root.join("local-app-data"))
    }

    #[test]
    fn native_removal_notification_queue_keeps_the_send_acceptance_boundary() {
        use crate::delivery::NotificationDelivery;
        use std::thread;

        let project_root = Path::new(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .and_then(Path::parent)
            .unwrap();
        for ordering in ["eligible", "accepted", "sending"] {
            let directory = tempfile::tempdir().unwrap();
            let config = directory.path().join("config.toml");
            let database = directory.path().join("watcher.sqlite3");
            fs::write(
                &config,
                format!(
                    "database_file = {}\nmodel_base_url = \"http://127.0.0.1:9/v1\"\n\
                     model_name = \"fixture\"\nmodel_require_auth = false\n\
                     notifications_enabled = true\nretention_days = 100\ntimezone = \"UTC\"\n",
                    toml_path_literal(&database),
                ),
            )
            .unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
            }
            // Reuse the public native DB fixture adapters. The transport below
            // still runs the production source engine, without patched gateways.
            let fixture = Command::new("uv")
                .args(["run", "--project"])
                .arg(project_root)
                .args(["python", "-c"])
                .arg(
                    r#"
import json,sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1])/'tests'))
from test_db import Store
from test_thread_reconcile import seed,KEY,NOW
from test_service import FakeModel
from eom_email_watcher.source_locks import source_lock_path
store=Store(Path(sys.argv[2]));store.initialize()
store.register_mail_account('gmail','mailbox',display_name='Fixture')
store.reconcile_mailbox_identity('gmail','mailbox',KEY)
vendor=store.create_vendor('Fixture vendor');store.add_vendor_address(vendor,'vendor@example.com')
seed(store,'m',rfc_message_id='root@fixture',subject='Private root subject')
for i in range(32): seed(store,f'copy-{i}',rfc_message_id=f'copy-{i}@fixture')
seed(store,'other',rfc_message_id='other@fixture',thread_id='other-thread',subject='Other subject')
with store.connection() as db:
 db.execute("UPDATE messages SET logical_of='m' WHERE message_id LIKE 'copy-%'")
for message_id in ['m','other']:
 store.mark_analyzed(message_id,FakeModel().analyze().model_dump(),now=NOW)
assert {item.message_id for item in store.notification_intents()}=={'m','other'}
source_lock=source_lock_path(store.path,'m')
source_lock.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
print(json.dumps(str(source_lock)))
"#,
                )
                .arg(project_root)
                .arg(&database)
                .output()
                .unwrap();
            assert!(
                fixture.status.success(),
                "Native notification fixture: {}",
                String::from_utf8_lossy(&fixture.stderr)
            );
            let source_lock: PathBuf = serde_json::from_slice(&fixture.stdout).unwrap();
            let _source_holder = HostOperationLock::acquire(&source_lock).unwrap();
            let engine = real_engine(config);
            let snapshot = engine.admission_snapshot().unwrap();
            engine.install_admission_binding(
                AdmissionLease::new(),
                snapshot.token,
                Arc::new(|_, _| {}),
            );
            let prepare = || {
                engine
                    .prepare_inbox_removal("delete".into(), Some("m".into()))
                    .unwrap()
                    .request_id
            };
            let prepared_key = prepare();
            if ordering == "accepted" {
                let accepted = engine
                    .delete_inbox_item("m".into(), prepared_key.clone())
                    .unwrap();
                assert_eq!(accepted.removal.outcome, InboxRemovalOutcome::Deferred);
                assert_eq!(accepted.removal.pending, 1);
            }
            let shown = directory.path().join("shown.jsonl");
            let started = directory.path().join("platform-started");
            let release = directory.path().join("platform-release");
            if ordering != "sending" {
                fs::write(&release, b"release").unwrap();
            }
            let delivery = NotificationDelivery::with_notification_command(
                if cfg!(windows) { "python" } else { "python3" },
                vec![
                    "-c".into(),
                    r#"import json,sys,time
from pathlib import Path
payload=json.load(sys.stdin)
Path(sys.argv[2]).write_text('started')
while not Path(sys.argv[3]).exists(): time.sleep(.005)
with open(sys.argv[1],'a') as output: output.write(json.dumps(payload)+'\n')
"#
                    .into(),
                    shown.clone().into_os_string(),
                    started.clone().into_os_string(),
                    release.clone().into_os_string(),
                ],
            );
            let worker_engine = engine.clone();
            let worker = thread::spawn(move || {
                delivery.deliver_with_cancellation(
                    &worker_engine,
                    crate::STARTUP_DELIVERY_TIMEOUT,
                    CancellationToken::new(),
                )
            });
            if ordering == "sending" {
                let wait = Instant::now();
                while !started.exists() && !worker.is_finished() {
                    assert!(
                        wait.elapsed() < Duration::from_secs(10),
                        "Platform send did not start"
                    );
                    thread::sleep(Duration::from_millis(5));
                }
                let result = engine.delete_inbox_item("m".into(), prepared_key);
                // Release before assertions, so an unexpected acceptance cannot
                // strand the controlled helper or its delivery worker.
                fs::write(&release, b"release").unwrap();
                let delivered = worker.join().unwrap();
                assert!(started.exists());
                assert_eq!(
                    result
                        .expect_err(
                            "Acceptance must not enter between queue selection and send/ack"
                        )
                        .code,
                    "runtime_error",
                );
                let delivered = delivered.unwrap();
                assert_eq!(delivered.delivered, 2);
                assert_eq!(delivered.failed, 0);
                assert_eq!(delivered.remaining, 0);
                let accepted = engine.delete_inbox_item("m".into(), prepare()).unwrap();
                assert_eq!(accepted.removal.outcome, InboxRemovalOutcome::Deferred);
            } else {
                let delivered = worker.join().unwrap().unwrap();
                assert_eq!(
                    delivered.delivered,
                    if ordering == "accepted" { 1 } else { 2 }
                );
                assert_eq!(delivered.failed, 0);
                assert_eq!(delivered.remaining, 0);
            }
            let payloads: Vec<Value> = fs::read_to_string(&shown)
                .unwrap()
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect();
            assert_eq!(payloads.len(), if ordering == "accepted" { 1 } else { 2 });
            assert_eq!(
                payloads
                    .iter()
                    .filter(|item| item["title"]
                        .as_str()
                        .unwrap()
                        .contains("Private root subject"))
                    .count(),
                usize::from(ordering != "accepted")
            );
            assert_eq!(
                payloads
                    .iter()
                    .filter(|item| item["title"].as_str().unwrap().contains("Other subject"))
                    .count(),
                1
            );
            let retained = Command::new("uv")
                .args(["run", "--project"])
                .arg(project_root)
                .args(["python", "-c", "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]); print(db.execute(\"SELECT COUNT(*) FROM messages WHERE message_id='m' OR logical_of='m'\").fetchone()[0])"])
                .arg(&database)
                .output()
                .unwrap();
            assert!(retained.status.success());
            assert_eq!(
                String::from_utf8_lossy(&retained.stdout).trim(),
                "33",
                "The queue must exclude accepted retained content, not rely on physical deletion"
            );
        }
    }

    fn toml_path_literal(path: &Path) -> String {
        serde_json::to_string(&path.to_string_lossy()).expect("serialize test config path")
    }

    #[test]
    fn toml_path_literal_escapes_windows_separators() {
        assert_eq!(
            toml_path_literal(Path::new(r"C:\Users\Watcher\state.sqlite3")),
            r#""C:\\Users\\Watcher\\state.sqlite3""#
        );
    }

    #[test]
    fn real_engine_initializes_missing_config_once() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let config_path = directory.path().join("nested/config.toml");
        let engine = real_engine(config_path);

        assert!(!engine.config_present().expect("inspect missing config"));
        assert_eq!(
            engine
                .initialize_config(
                    "UTC".into(),
                    "http://127.0.0.1:8080/v1".into(),
                    "local-model".into(),
                    "0123456789abcdef0123456789abcdef".into(),
                )
                .expect("initialize first-run config"),
            ConfigInitialization {
                created: true,
                desktop_initialization_receipt: "0123456789abcdef0123456789abcdef".into(),
                settings: EngineSettings {
                    local_model: LocalModelSettings {
                        editable: true,
                        endpoint: "http://127.0.0.1:8080/v1".into(),
                        model: "local-model".into(),
                    },
                    notifications_enabled: true,
                    poll_interval_minutes: 5,
                    polling_supported: true,
                    retention_days: 180,
                    timezone: "UTC".into(),
                },
            }
        );
        assert!(engine.config_present().expect("inspect created config"));
        assert_eq!(
            engine
                .initialize_config(
                    "UTC".into(),
                    "http://127.0.0.1:8080/v1".into(),
                    "local-model".into(),
                    "0123456789abcdef0123456789abcdef".into(),
                )
                .expect_err("existing config must not be replaced")
                .code,
            "conflict"
        );
    }

    #[test]
    fn desktop_operations_use_real_engine_contract() {
        let directory = tempfile::tempdir().expect("temporary directory");
        let config_path = directory.path().join("config.toml");
        let database_path = directory.path().join("watcher.sqlite3");
        let gmail_credentials_path = directory.path().join("gmail-credentials.json");
        let gmail_token_path = directory.path().join("gmail-token.json");
        fs::write(
            &config_path,
            format!(
                r#"database_file = {}
gmail_credentials_file = {}
gmail_token_file = {}
model_base_url = "http://127.0.0.1:9/v1"
model_name = "local-model"
model_require_auth = false
notifications_enabled = true
timezone = "UTC"
"#,
                toml_path_literal(&database_path),
                toml_path_literal(&gmail_credentials_path),
                toml_path_literal(&gmail_token_path)
            ),
        )
        .expect("write config");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            fs::set_permissions(directory.path(), fs::Permissions::from_mode(0o700))
                .expect("secure config parent");
            fs::set_permissions(&config_path, fs::Permissions::from_mode(0o600))
                .expect("secure config file");
        }
        let engine = real_engine(config_path.clone());
        let snapshot = engine
            .admission_snapshot()
            .expect("obtain atomic admission snapshot");
        engine
            .compare_admission(&snapshot.token)
            .expect("snapshot remains current before guarded work");
        engine.install_admission_binding(
            AdmissionLease::new(),
            snapshot.token,
            Arc::new(|_, _| {}),
        );

        let health = engine.health().expect("read engine health");
        let accounts = engine.mail_accounts().expect("read email accounts");
        assert_eq!(
            engine
                .connect_entitlement_status()
                .expect("read entitlement status without watcher configuration coupling"),
            ConnectEntitlementStatus {
                state: ConnectEntitlementState::AuthorityUnavailable,
                active: false,
                automations_active: false,
            }
        );
        assert_eq!(
            health.database,
            DatabaseHealth {
                ok: true,
                initialized: false
            }
        );
        assert!(!health.gmail.credentials_configured);
        assert!(!health.gmail.connected);
        assert!(!health.gmail.label_watch_configured);
        assert_eq!(accounts.accounts.len(), 1);
        assert_eq!(accounts.accounts[0].provider, "gmail");
        assert_eq!(accounts.accounts[0].account_id, "gmail-default");
        assert!(accounts.accounts[0].active);
        assert!(!accounts.accounts[0].connected);
        assert_eq!(
            engine
                .authorize_gmail()
                .expect_err("missing credentials must prevent Gmail authorization")
                .code,
            "gmail_error"
        );
        assert_eq!(health.local_model.endpoint, "http://127.0.0.1:9/v1");
        assert_eq!(health.local_model.model, "local-model");
        assert_eq!(health.watchlist_count, 0);
        assert_eq!(
            engine
                .run_with_operation_lock(|| {
                    Ok((
                        engine.pending_notifications_under_host_lock(25)?,
                        engine.pending_notification_count_under_host_lock()?,
                    ))
                })
                .expect("host lock must permit lock-aware notification reads"),
            (vec![], 0)
        );
        let clear_key = engine
            .prepare_inbox_removal("clear".into(), None)
            .expect("prepare clear before mutation")
            .request_id;
        assert_eq!(
            engine
                .inbox_removal_status(clear_key.clone(), Some("clear".into()), None)
                .expect_err("unaccepted prepared key must have no receipt")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .run_with_operation_lock(|| engine.clear_inbox(clear_key.clone()))
                .expect_err("Python mutation must contend with the Rust host lock")
                .code,
            "runtime_error"
        );
        let cleared = engine
            .clear_inbox(clear_key.clone())
            .expect("released host lock is reusable");
        assert_eq!(cleared.deleted, 0);
        let recovered = real_engine(config_path.clone())
            .inbox_removal_status(clear_key.clone(), None, None)
            .expect("reopened native transport reads the persisted receipt");
        assert_eq!(recovered, cleared.removal);
        assert_eq!(
            engine
                .clear_inbox(clear_key)
                .expect("retry the retained request"),
            cleared
        );
        let unaccepted = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .expect("durably prepare without accepting")
            .request_id;
        // Exercise the native journal's real atomic writer below the database
        // root already validated by host.operation_lock. The shared SDK owns
        // Windows ACL inspection; native code adds no second ACL policy.
        let assert_journal_private = || {
            let operation_lock = database_path.with_file_name("watcher.sqlite3.check.lock");
            let journal = crate::inbox_removal::journal_path(&operation_lock);
            assert!(journal.is_file());
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                assert_eq!(
                    fs::metadata(&journal).unwrap().permissions().mode() & 0o777,
                    0o600
                );
            }
            #[cfg(windows)]
            {
                let project_root = Path::new(env!("CARGO_MANIFEST_DIR"))
                    .parent()
                    .and_then(Path::parent)
                    .unwrap();
                let proof = Command::new("uv")
                    .args(["run", "--project"])
                    .arg(project_root)
                    .args(["python", "-c"])
                    .arg(
                        "import sys; from pathlib import Path; \
                         from connect_automate.connect_windows import \
                         validate_private_directory, validate_private_regular_file; \
                         root=Path(sys.argv[1]); \
                         validate_private_directory(root, root=root); \
                         validate_private_regular_file(Path(sys.argv[2]), root=root)",
                    )
                    .arg(directory.path())
                    .arg(&journal)
                    .output()
                    .expect("run shared SDK journal privacy proof");
                assert!(
                    proof.status.success(),
                    "native recovery journal must inherit private DB root: {}",
                    String::from_utf8_lossy(&proof.stderr)
                );
            }
        };
        assert_journal_private();
        let reopened = real_engine(config_path.clone());
        let reopened_snapshot = reopened.admission_snapshot().unwrap();
        reopened.install_admission_binding(
            AdmissionLease::new(),
            reopened_snapshot.token,
            Arc::new(|_, _| {}),
        );
        assert!(
            reopened
                .saved_inbox_removals()
                .unwrap()
                .iter()
                .any(|saved| saved.request_id == unaccepted)
        );
        assert_eq!(
            reopened
                .recover_inbox_removal_status(unaccepted.clone(), None, None)
                .unwrap_err()
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .clear_saved_inbox(unaccepted.clone())
                .unwrap_err()
                .code,
            "invalid_request"
        );
        assert_eq!(
            engine
                .inbox_removal_status(unaccepted.clone(), Some("clear".into()), None)
                .unwrap_err()
                .code,
            "not_found",
            "Recovery must not accept the old request"
        );
        let saved_key = engine
            .prepare_saved_inbox_removal("clear".into(), None)
            .unwrap()
            .request_id;
        assert_ne!(unaccepted, saved_key);
        assert_journal_private();
        // Discard the mutation response, then recover from a fresh transport.
        engine.clear_saved_inbox(saved_key.clone()).unwrap();
        assert_eq!(
            reopened
                .run_with_operation_lock(|| {
                    reopened.recover_inbox_removal_status(saved_key.clone(), None, None)
                })
                .unwrap_err()
                .code,
            "operation_busy"
        );
        let recovered = reopened
            .recover_inbox_removal_status(saved_key.clone(), None, None)
            .unwrap();
        assert_eq!(recovered.request_id, saved_key);
        assert_eq!(
            (recovered.requested, recovered.completed, recovered.pending),
            (0, 0, 0)
        );
        assert_eq!(recovered.outcome, InboxRemovalOutcome::Completed);
        assert!(
            reopened
                .saved_inbox_removals()
                .unwrap()
                .iter()
                .any(|saved| saved.request_id == saved_key)
        );

        assert_eq!(
            engine
                .settings_with_timeout(Duration::from_secs(5))
                .expect("read engine settings"),
            EngineSettings {
                local_model: LocalModelSettings {
                    editable: true,
                    endpoint: "http://127.0.0.1:9/v1".into(),
                    model: "local-model".into(),
                },
                notifications_enabled: true,
                poll_interval_minutes: 5,
                polling_supported: true,
                retention_days: 180,
                timezone: "UTC".into(),
            }
        );
        assert_eq!(
            engine
                .update_settings(0, 180, true, None, None)
                .expect_err("invalid polling cadence must fail")
                .code,
            "invalid_request"
        );
        assert_eq!(
            engine
                .update_settings(
                    45,
                    365,
                    false,
                    Some("http://localhost:8080/v1/".into()),
                    Some("replacement-model".into()),
                )
                .expect("update safe desktop settings"),
            EngineSettings {
                local_model: LocalModelSettings {
                    editable: true,
                    endpoint: "http://localhost:8080/v1".into(),
                    model: "replacement-model".into(),
                },
                notifications_enabled: false,
                poll_interval_minutes: 45,
                polling_supported: true,
                retention_days: 365,
                timezone: "UTC".into(),
            }
        );
        assert_eq!(
            engine.settings().expect("read updated desktop settings"),
            EngineSettings {
                local_model: LocalModelSettings {
                    editable: true,
                    endpoint: "http://localhost:8080/v1".into(),
                    model: "replacement-model".into(),
                },
                notifications_enabled: false,
                poll_interval_minutes: 45,
                polling_supported: true,
                retention_days: 365,
                timezone: "UTC".into(),
            }
        );
        let refreshed_admission = engine
            .admission_snapshot()
            .expect("refresh admission after settings mutation");
        engine
            .compare_admission(&refreshed_admission.token)
            .expect("refreshed admission remains current");
        engine.install_admission_binding(
            AdmissionLease::new(),
            refreshed_admission.token,
            Arc::new(|_, _| {}),
        );

        assert_eq!(
            engine.check().expect("inactive check without Gmail"),
            CheckResult {
                mailbox_poll_state: None,
                active: false,
                reason: None,
                discovered: 0,
                summarized: 0,
                fallback_notified: 0,
                purged: 0,
                stale_cursor_recovered: false,
                pending_notifications: 0,
                automation_processed: 0,
                automation_review_required: 0,
                recovery_pending: None,
                recovery_state: None,
                recovery_failure_code: None,
                recovery_next_retry_at: None,
            }
        );
        assert_eq!(engine.list().expect("list empty watchlist"), vec![]);
        assert_eq!(
            engine
                .query_inbox(InboxQuery {
                    limit: 20,
                    cursor: None,
                    provider: None,
                    account_id: None,
                    sender: None,
                    sender_query: None,
                    priority: None,
                    category: None,
                    status: None,
                    keyword: None,
                })
                .expect("list empty inbox")
                .items,
            vec![]
        );
        let clear_key = engine
            .prepare_inbox_removal("clear".into(), None)
            .expect("prepare empty clear")
            .request_id;
        assert_eq!(
            engine
                .clear_inbox(clear_key)
                .expect("clear empty inbox")
                .deleted,
            0
        );
        let delete_key = engine
            .prepare_inbox_removal("delete".into(), Some("missing-message".into()))
            .expect("prepare missing delete")
            .request_id;
        assert_eq!(
            engine
                .delete_inbox_item("missing-message".into(), delete_key)
                .expect_err("missing inbox item must not be deleted")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .attachment_capabilities("missing-message".into(), "2".into())
                .expect_err("missing attachment must not discover capabilities")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .invoke_attachment_capability(
                    "22222222-2222-4222-8222-222222222222".into(),
                    "missing-message".into(),
                    "2".into(),
                    ConnectProviderIdentity {
                        app_id: "document-summarizer".into(),
                        version: "0.1.0".into(),
                        instance_id: "11111111-1111-4111-8111-111111111111".into(),
                    },
                    ConnectCapabilityRef {
                        id: "document.summarize".into(),
                        version: "1.0".into(),
                    },
                    BTreeMap::new(),
                    false,
                )
                .expect_err("missing attachment must not invoke a capability")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .present_capability_output(
                    "missing-message".into(),
                    "2".into(),
                    "22222222-2222-4222-8222-222222222222".into(),
                    "33333333-3333-4333-8333-333333333333".into(),
                )
                .expect_err("missing capability output must not be presented")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .export_capability_output(
                    "missing-message".into(),
                    "2".into(),
                    "22222222-2222-4222-8222-222222222222".into(),
                    "33333333-3333-4333-8333-333333333333".into(),
                    directory.path().to_path_buf(),
                )
                .expect_err("missing capability output must not be exported")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .requeue_analysis("missing-message".into())
                .expect_err("missing analysis must not be requeued")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .pending_notifications(25)
                .expect("list pending notifications"),
            vec![]
        );
        let missing_notification = NotificationIntent {
            analysis_at: Some("2026-08-28T12:00:00+00:00".into()),
            body: "Missing notification".into(),
            kind: "analysis".into(),
            message_id: "missing-message".into(),
            priority: "normal".into(),
            revision: Some("2026-08-28T12:00:00+00:00".into()),
            subject_id: Some("missing-message".into()),
            subject_type: Some("message".into()),
            title: "Missing notification".into(),
        };
        assert_eq!(
            engine
                .acknowledge_notification(&missing_notification)
                .expect_err("missing notification must fail")
                .code,
            "not_found"
        );
        let added = engine
            .add(
                "Person <WATCHED@Example.com>".into(),
                Some("Watched".into()),
            )
            .expect("add sender");
        assert_eq!(
            added,
            WatchedSender {
                email: "watched@example.com".into(),
                name: Some("Watched".into()),
                admission_active: true,
            }
        );
        assert_eq!(engine.list().expect("list sender"), vec![added]);
        assert_eq!(
            engine
                .remove("WATCHED@example.com".into())
                .expect("remove sender")
                .email,
            "watched@example.com"
        );
        assert_eq!(engine.list().expect("list final watchlist"), vec![]);

        let missing = engine
            .remove("missing@example.com".into())
            .expect_err("missing sender must fail");
        assert_eq!(missing.code, "not_found");

        // Vendors: reads and removals are never gated; adds need Connect.
        assert_eq!(engine.list_vendors().expect("list vendors"), vec![]);
        assert_eq!(
            engine
                .create_vendor("Acme Supply".into())
                .expect_err("vendor creation needs Connect")
                .code,
            "connect_entitlement_required"
        );
        assert_eq!(
            engine
                .delete_vendor("00000000-0000-4000-8000-000000000000".into(), true)
                .expect_err("missing vendor must fail")
                .code,
            "not_found"
        );
        assert_eq!(
            engine
                .remove_vendor_address(
                    "not-a-vendor-id".into(),
                    "billing@acme.example".into(),
                    false,
                )
                .expect_err("invalid vendor id must fail")
                .code,
            "invalid_request"
        );
    }
}
