use std::{
    env, fs,
    io::{Read, Seek, SeekFrom, Write},
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;

use tauri::{AppHandle, Manager};

pub const GATEWAY_PORT: u16 = 51718;
/// The dev-identity build gets its own gateway port: separating app-data
/// alone is not enough when both shells bind the same loopback port —
/// whichever starts second would fail to boot its backend at all.
pub const DEV_GATEWAY_PORT: u16 = 51918;
pub const DEV_BUNDLE_IDENTIFIER: &str = "com.caberos.dev";

pub fn gateway_port_for(identifier: &str) -> u16 {
    if identifier == DEV_BUNDLE_IDENTIFIER {
        DEV_GATEWAY_PORT
    } else {
        GATEWAY_PORT
    }
}

const DEFAULT_LOG_MAX_BYTES: u64 = 10 * 1024 * 1024;
const DEFAULT_LOG_BACKUP_COUNT: usize = 3;

/// Windows process-tree termination.
///
/// On Unix the gateway runs in its own process group and a single negative-PID
/// SIGKILL takes the whole tree down. Windows has no process groups in that
/// sense: `Child::kill()` terminates only the direct child, leaving anything it
/// spawned alive. Because the gateway binds a fixed port, one surviving
/// grandchild makes the *next* launch hang on "Connecting to CaberOS" with
/// nothing in the log naming the cause.
///
/// A Job Object with KILL_ON_JOB_CLOSE fixes that, and unlike an explicit kill
/// it also covers the case where the app is force-killed from Task Manager —
/// closing the handle is done by the kernel, not by our exit path.
#[cfg(windows)]
mod win_job {
    use std::ffi::c_void;

    use windows::Win32::Foundation::{CloseHandle, HANDLE};
    use windows::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };
    use windows::Win32::System::Threading::{
        OpenProcess, PROCESS_SET_QUOTA, PROCESS_TERMINATE,
    };

    /// Owns a job object that kills its members when the handle closes.
    pub struct JobObject(HANDLE);

    // The handle is only ever touched behind the GatewayProcess mutex.
    unsafe impl Send for JobObject {}
    unsafe impl Sync for JobObject {}

    impl JobObject {
        /// Create a kill-on-close job and put `pid` in it.
        pub fn assign(pid: u32) -> Result<Self, String> {
            unsafe {
                let job = CreateJobObjectW(None, None)
                    .map_err(|error| format!("could not create job object: {error}"))?;

                let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
                info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
                if let Err(error) = SetInformationJobObject(
                    job,
                    JobObjectExtendedLimitInformation,
                    &info as *const _ as *const c_void,
                    std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
                ) {
                    let _ = CloseHandle(job);
                    return Err(format!("could not configure job object: {error}"));
                }

                let process = match OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, false, pid) {
                    Ok(handle) => handle,
                    Err(error) => {
                        let _ = CloseHandle(job);
                        return Err(format!("could not open gateway process: {error}"));
                    }
                };

                let assigned = AssignProcessToJobObject(job, process);
                let _ = CloseHandle(process);

                if let Err(error) = assigned {
                    let _ = CloseHandle(job);
                    return Err(format!("could not assign gateway to job object: {error}"));
                }

                Ok(Self(job))
            }
        }
    }

    impl Drop for JobObject {
        fn drop(&mut self) {
            // Closing the last handle terminates every process in the job.
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }
}

struct RotatingLog {
    path: PathBuf,
    file: fs::File,
    bytes_written: u64,
    max_bytes: u64,
    backup_count: usize,
}

impl RotatingLog {
    fn open(path: PathBuf, max_bytes: u64, backup_count: usize) -> std::io::Result<Self> {
        let file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&path)?;
        let bytes_written = file.metadata()?.len();
        let mut log = Self {
            path,
            file,
            bytes_written,
            max_bytes,
            backup_count,
        };
        if log.max_bytes > 0 && log.bytes_written >= log.max_bytes {
            log.rotate()?;
        }
        Ok(log)
    }

    fn backup_path(&self, index: usize) -> PathBuf {
        PathBuf::from(format!("{}.{}", self.path.display(), index))
    }

    fn rotate(&mut self) -> std::io::Result<()> {
        self.file.flush()?;
        if self.backup_count == 0 {
            self.file.set_len(0)?;
        } else {
            for index in (1..=self.backup_count).rev() {
                let source = if index == 1 {
                    self.path.clone()
                } else {
                    self.backup_path(index - 1)
                };
                let destination = self.backup_path(index);
                if destination.exists() {
                    fs::remove_file(&destination)?;
                }
                if source.exists() {
                    fs::rename(source, destination)?;
                }
            }
        }
        self.file = fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(&self.path)?;
        self.bytes_written = 0;
        Ok(())
    }

    fn write_bytes(&mut self, bytes: &[u8]) -> std::io::Result<()> {
        if self.max_bytes > 0
            && self.bytes_written > 0
            && self.bytes_written + bytes.len() as u64 > self.max_bytes
        {
            self.rotate()?;
        }
        self.file.write_all(bytes)?;
        self.file.flush()?;
        self.bytes_written += bytes.len() as u64;
        Ok(())
    }
}

fn forward_output<R: Read + Send + 'static>(mut reader: R, log: Arc<Mutex<RotatingLog>>) {
    std::thread::spawn(move || {
        let mut buffer = [0_u8; 8192];
        loop {
            let bytes_read = match reader.read(&mut buffer) {
                Ok(0) | Err(_) => break,
                Ok(bytes_read) => bytes_read,
            };
            let Ok(mut log) = log.lock() else {
                break;
            };
            if log.write_bytes(&buffer[..bytes_read]).is_err() {
                break;
            }
        }
    });
}

pub struct GatewayProcess {
    child: Arc<Mutex<Option<Child>>>,
    port: Mutex<Option<u16>>,
    /// Set when the gateway dies on its own (port conflict, crash) — the
    /// frontend reads it to stop spinning on "Starting the local gateway…"
    /// and name the cause. Intentional kills via `stop()` don't set it.
    last_error: Arc<Mutex<Option<String>>>,
    stopping: Arc<AtomicBool>,
    /// Held for the lifetime of the gateway; dropping it kills the process tree.
    #[cfg(windows)]
    job: Mutex<Option<win_job::JobObject>>,
}

impl Drop for GatewayProcess {
    fn drop(&mut self) {
        self.stop();
    }
}

impl GatewayProcess {
    pub fn new() -> Self {
        Self {
            child: Arc::new(Mutex::new(None)),
            port: Mutex::new(None),
            last_error: Arc::new(Mutex::new(None)),
            stopping: Arc::new(AtomicBool::new(false)),
            #[cfg(windows)]
            job: Mutex::new(None),
        }
    }

    pub fn port(&self) -> Option<u16> {
        self.port.lock().ok().and_then(|port| *port)
    }

    pub fn is_running(&self) -> bool {
        self.child
            .lock()
            .map(|child| child.is_some())
            .unwrap_or(false)
    }

    pub fn last_error(&self) -> Option<String> {
        self.last_error.lock().ok().and_then(|error| error.clone())
    }

    pub fn start(&self, app: &AppHandle) -> Result<(), String> {
        let result = self.start_inner(app);
        if let Err(error) = &result {
            // The monitor thread only covers post-spawn exits; spawn-time
            // failures would otherwise be invisible to error_detail().
            if let Ok(mut slot) = self.last_error.lock() {
                *slot = Some(error.clone());
            }
        }
        result
    }

    fn start_inner(&self, app: &AppHandle) -> Result<(), String> {
        let Some(executable) = gateway_executable(app)? else {
            return Ok(());
        };

        self.stopping.store(false, Ordering::SeqCst);
        if let Ok(mut error) = self.last_error.lock() {
            *error = None;
        }

        let port = gateway_port_for(&app.config().identifier);

        let data_dir = app
            .path()
            .app_data_dir()
            .map_err(|error| format!("could not resolve CaberOS app-data directory: {error}"))?;
        fs::create_dir_all(&data_dir)
            .map_err(|error| format!("could not create CaberOS app-data directory: {error}"))?;
        let log_dir = data_dir.join("logs");
        fs::create_dir_all(&log_dir)
            .map_err(|error| format!("could not create CaberOS log directory: {error}"))?;
        let log_path = log_dir.join("gateway.log");
        let max_log_bytes = env::var("AGENTOS_LOG_MAX_BYTES")
            .ok()
            .and_then(|value| value.parse().ok())
            .unwrap_or(DEFAULT_LOG_MAX_BYTES);
        let log_backup_count = env::var("AGENTOS_LOG_BACKUP_COUNT")
            .ok()
            .and_then(|value| value.parse().ok())
            .unwrap_or(DEFAULT_LOG_BACKUP_COUNT);
        let log = Arc::new(Mutex::new(
            RotatingLog::open(log_path, max_log_bytes, log_backup_count)
                .map_err(|error| format!("could not open CaberOS gateway log: {error}"))?,
        ));
        let log_level = env::var("AGENTOS_LOG_LEVEL").unwrap_or_else(|_| "warning".to_string());
        let log_access = env::var("AGENTOS_LOG_ACCESS").unwrap_or_else(|_| "false".to_string());

        let mut command = Command::new(&executable);
        command
            .current_dir(&data_dir)
            .env("AGENTOS_CONTROL_PLANE_HOST", "127.0.0.1")
            .env("AGENTOS_CONTROL_PLANE_PORT", port.to_string())
            .env("AGENTOS_DB_PATH", data_dir.join("agentos.db"))
            .env("AGENTOS_SECRET_KEY_PATH", data_dir.join("secret.key"))
            .env("AGENTOS_WORKSPACE_ROOT", data_dir.join("workspaces"))
            .env("AGENTOS_KNOWLEDGE_ROOT", data_dir.join("knowledge"))
            .env("AGENTOS_AGENT_HOME_ROOT", data_dir.join("agents"))
            .env("AGENTOS_LOG_LEVEL", log_level)
            .env("AGENTOS_LOG_ACCESS", log_access)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());

        // Point the gateway at the bundled skills directory (Tauri resource).
        let resource_dir = app
            .path()
            .resource_dir()
            .map_err(|error| format!("could not resolve CaberOS resource directory: {error}"))?;
        let skills_dir = resource_dir.join("resources").join("skills");
        if skills_dir.is_dir() {
            command.env("AGENTOS_SKILLS_DIR", &skills_dir);
        }

        // Windows installers bundle the MXC shell sandbox; tell the gateway where it is.
        let mxc_exe = resource_dir.join("resources").join("mxc").join("wxc-exec.exe");
        if mxc_exe.is_file() {
            command.env("CABEROS_MXC_EXE_PATH", &mxc_exe);
        }

        // macOS bundles the signed desktop helper for computer use; the
        // backend resolves it before any other candidate (TCC grants anchor
        // on its stable-identity signature).
        let helper = resource_dir
            .join("resources")
            .join("helper")
            .join("caberos-desktop-helper");
        if helper.is_file() {
            command.env("CABEROS_DESKTOP_HELPER_PATH", &helper);
        }

        #[cfg(unix)]
        command.process_group(0);

        // The gateway is a console-subsystem binary; without CREATE_NO_WINDOW
        // Windows allocates it a visible terminal next to the app window.
        #[cfg(windows)]
        command.creation_flags(0x08000000 /* CREATE_NO_WINDOW */);

        let mut child = command.spawn().map_err(|error| {
            format!(
                "could not start CaberOS gateway at {}: {error}",
                executable.display()
            )
        })?;

        if let Some(status) = child
            .try_wait()
            .map_err(|error| format!("could not inspect CaberOS gateway process: {error}"))?
        {
            return Err(format!(
                "CaberOS gateway exited immediately with status {status}"
            ));
        }

        // Put the gateway in a kill-on-close job immediately, so the window in
        // which a spawned grandchild could escape supervision is as small as
        // possible. A failure here is logged, not fatal: losing tree-cleanup is
        // much better than refusing to launch the app.
        #[cfg(windows)]
        {
            match win_job::JobObject::assign(child.id()) {
                Ok(job) => {
                    if let Ok(mut slot) = self.job.lock() {
                        *slot = Some(job);
                    }
                }
                Err(error) => {
                    log::warn!(
                        "CaberOS gateway is not under job-object supervision ({error}); \
                         a crash may leave a process holding port {port}"
                    );
                }
            }
        }

        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "CaberOS gateway stdout was not captured".to_string())?;
        let stderr = child
            .stderr
            .take()
            .ok_or_else(|| "CaberOS gateway stderr was not captured".to_string())?;
        forward_output(stdout, Arc::clone(&log));
        forward_output(stderr, log);

        let mut process = self
            .child
            .lock()
            .map_err(|_| "CaberOS gateway process lock was poisoned".to_string())?;
        *process = Some(child);
        let mut gateway_port = self
            .port
            .lock()
            .map_err(|_| "CaberOS gateway port lock was poisoned".to_string())?;
        *gateway_port = Some(port);
        drop(gateway_port);
        drop(process);

        // Watch the child for a spontaneous death — a port conflict or a
        // startup crash otherwise leaves the frontend polling a port that
        // will never answer. `stop()` removes the child from the slot (and
        // sets `stopping`), which is how an intentional kill is told apart
        // from the gateway dying on its own.
        let monitor_child = Arc::clone(&self.child);
        let monitor_error = Arc::clone(&self.last_error);
        let monitor_stopping = Arc::clone(&self.stopping);
        std::thread::spawn(move || loop {
            std::thread::sleep(Duration::from_millis(500));
            let Ok(mut guard) = monitor_child.lock() else {
                break;
            };
            let Some(child) = guard.as_mut() else {
                break;
            };
            match child.try_wait() {
                Ok(Some(status)) => {
                    if !monitor_stopping.load(Ordering::SeqCst) {
                        if let Ok(mut slot) = monitor_error.lock() {
                            *slot =
                                Some(format!("CaberOS gateway exited with status {status}"));
                        }
                    }
                    *guard = None;
                    break;
                }
                Ok(None) => {}
                Err(_) => break,
            }
        });
        Ok(())
    }

    /// The gateway's own diagnosis, read back from its log: the entry point
    /// writes a FATAL line naming the port holder before exiting, which is
    /// far more useful than a bare exit code.
    pub fn error_detail(&self, log_path: &std::path::Path) -> Option<String> {
        let base = self.last_error()?;
        let mut file = fs::File::open(log_path).ok()?;
        let len = file.metadata().ok()?.len();
        file.seek(SeekFrom::Start(len.saturating_sub(64 * 1024))).ok()?;
        let mut tail = Vec::new();
        file.read_to_end(&mut tail).ok()?;
        let fatal = String::from_utf8_lossy(&tail)
            .lines()
            .rev()
            .find(|line| line.contains("FATAL"))
            .map(|line| line.trim().to_string());
        Some(match fatal {
            Some(line) => format!("{line} (log: {})", log_path.display()),
            None => format!("{base}. See {}", log_path.display()),
        })
    }

    pub fn stop(&self) {
        self.stopping.store(true, Ordering::SeqCst);
        let Ok(mut process) = self.child.lock() else {
            return;
        };

        if let Some(mut child) = process.take() {
            #[cfg(unix)]
            unsafe {
                libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL);
            }
            #[cfg(not(unix))]
            let _ = child.kill();
            let _ = child.wait();
        }

        // Dropping the job handle terminates anything the gateway spawned that
        // survived the direct kill above.
        #[cfg(windows)]
        if let Ok(mut job) = self.job.lock() {
            *job = None;
        }

        if let Ok(mut port) = self.port.lock() {
            *port = None;
        }
    }
}

fn gateway_executable(app: &AppHandle) -> Result<Option<PathBuf>, String> {
    if let Some(path) = env::var_os("CABEROS_GATEWAY_EXECUTABLE") {
        return Ok(Some(PathBuf::from(path)));
    }

    let resource_dir = app
        .path()
        .resource_dir()
        .map_err(|error| format!("could not resolve CaberOS resource directory: {error}"))?;
    // PyInstaller --onedir names the *directory* after --name, but on Windows
    // the executable inside it carries a .exe suffix. Those two names differ,
    // so they cannot be the same string: joining the .exe name to itself finds
    // the binary on macOS and never finds it on Windows.
    let dir_name = "caberos-gateway";
    let file_name = if cfg!(windows) {
        "caberos-gateway.exe"
    } else {
        "caberos-gateway"
    };
    let candidates = [
        resource_dir
            .join("resources")
            .join("gateway")
            .join(dir_name)
            .join(file_name),
        resource_dir
            .join("resources")
            .join("gateway")
            .join(file_name),
        resource_dir.join("resources").join(file_name),
        resource_dir.join(file_name),
    ];

    Ok(candidates.into_iter().find(|candidate| candidate.is_file()))
}

#[cfg(test)]
mod tests {
    use std::{fs, time::SystemTime};

    use super::{gateway_port_for, RotatingLog, GATEWAY_PORT};

    #[test]
    fn uses_the_stable_oauth_callback_port() {
        assert_eq!(GATEWAY_PORT, 51718);
    }

    #[test]
    fn dev_identity_binds_its_own_gateway_port() {
        use super::{DEV_BUNDLE_IDENTIFIER, DEV_GATEWAY_PORT};
        assert_eq!(gateway_port_for(DEV_BUNDLE_IDENTIFIER), DEV_GATEWAY_PORT);
        assert_ne!(DEV_GATEWAY_PORT, GATEWAY_PORT);
        assert_eq!(gateway_port_for("com.caberos.desktop"), GATEWAY_PORT);
    }

    #[cfg(unix)]
    #[test]
    fn stop_reaps_owned_child_and_is_safe_to_repeat() {
        use std::os::unix::process::CommandExt;
        use std::process::Command;

        let gateway = super::GatewayProcess::new();
        let child = Command::new("/bin/sleep")
            .arg("30")
            .process_group(0)
            .spawn()
            .expect("test child should start");
        let pid = child.id() as libc::pid_t;
        *gateway.child.lock().unwrap() = Some(child);
        *gateway.port.lock().unwrap() = Some(GATEWAY_PORT);

        gateway.stop();
        gateway.stop();

        assert!(gateway.child.lock().unwrap().is_none());
        assert_eq!(gateway.port(), None);
        assert_eq!(gateway.last_error(), None);
        // stop() must reap the child, not merely send a signal.
        assert_eq!(
            unsafe { libc::waitpid(pid, std::ptr::null_mut(), libc::WNOHANG) },
            -1
        );
        assert_eq!(
            std::io::Error::last_os_error().raw_os_error(),
            Some(libc::ECHILD)
        );
    }

    #[test]
    fn rotates_gateway_logs_with_bounded_backups() {
        let directory = std::env::temp_dir().join(format!(
            "caberos-gateway-log-test-{}-{}",
            std::process::id(),
            SystemTime::now()
                .duration_since(SystemTime::UNIX_EPOCH)
                .expect("system clock should be after the Unix epoch")
                .as_nanos()
        ));
        fs::create_dir_all(&directory).expect("test directory should be created");
        let path = directory.join("gateway.log");
        let mut log = RotatingLog::open(path.clone(), 4, 2).expect("log should open");

        log.write_bytes(b"1234")
            .expect("first write should succeed");
        log.write_bytes(b"56").expect("second write should rotate");

        assert_eq!(fs::read(&path).expect("active log should exist"), b"56");
        assert_eq!(
            fs::read(directory.join("gateway.log.1")).expect("first backup should exist"),
            b"1234"
        );
        fs::remove_dir_all(directory).expect("test directory should be removed");
    }
}
