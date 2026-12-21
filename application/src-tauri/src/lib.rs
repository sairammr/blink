use once_cell::sync::Lazy;
use std::fs;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::Mutex;

#[cfg(windows)]
use std::os::windows::process::CommandExt;

// Directory name of the bundled Windows embeddable Python
const EMBEDDED_PYTHON_DIR: &str = "python-3.10.4-embed-amd64";

fn pid_file_path() -> PathBuf {
    std::env::temp_dir().join("tauri_blink.pid")
}

fn save_pid(pid: u32) {
    let _ = fs::write(pid_file_path(), pid.to_string());
}

fn load_pid() -> Option<u32> {
    fs::read_to_string(pid_file_path())
        .ok()
        .and_then(|s| s.trim().parse().ok())
}

fn clear_pid() {
    let _ = fs::remove_file(pid_file_path());
}

// Global holder for the spawned Python process
static CHILD_PROCESS: Lazy<Mutex<Option<Child>>> = Lazy::new(|| Mutex::new(None));

// True only if `pid` is alive AND is a Python process. A stale PID file may point at a
// PID that was reused by an unrelated process, which must never be killed.
fn is_our_python(pid: u32) -> bool {
    #[cfg(windows)]
    let output = Command::new("tasklist")
        .args(["/FI", &format!("PID eq {}", pid), "/FO", "CSV", "/NH"])
        .creation_flags(0x08000000) // CREATE_NO_WINDOW
        .output();

    #[cfg(unix)]
    let output = Command::new("ps")
        .args(["-p", &pid.to_string(), "-o", "comm="])
        .output();

    output
        .map(|o| String::from_utf8_lossy(&o.stdout).to_lowercase().contains("python"))
        .unwrap_or(false)
}

#[tauri::command]
fn start_python() -> Result<u32, String> {
    let mut guard = CHILD_PROCESS
        .lock()
        .map_err(|_| "process lock poisoned".to_string())?;

    // Prevent double spawn (in-memory)
    if guard.is_some() {
        return Err("Process already running".into());
    }

    // Prevent double spawn (from stored PID)
    if let Some(pid) = load_pid() {
        if is_our_python(pid) {
            return Err(format!("Process already running with PID {}", pid));
        }
        clear_pid(); // stale corpse removed
    }

    let python_exe = find_python_exe()
        .ok_or_else(|| "Python executable not found (set BLINK_PYTHON)".to_string())?;

    let blink_script = find_blink_py()
        .ok_or_else(|| "blink.py not found".to_string())?;

    let working_dir = blink_script
        .parent()
        .ok_or_else(|| "Could not determine blink.py directory".to_string())?;

    eprintln!("[DEBUG] Python exe: {}", python_exe.display());
    eprintln!("[DEBUG] blink.py script: {}", blink_script.display());

    let mut cmd = Command::new(&python_exe);
    cmd.arg(&blink_script)
        .current_dir(working_dir)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    // Hide console window on Windows
    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        cmd.creation_flags(CREATE_NO_WINDOW);
    }

    let mut child = cmd
        .spawn()
        .map_err(|e| format!("Failed to spawn Python: {}", e))?;

    let pid = child.id();
    save_pid(pid);

    // Drain stdout
    if let Some(stdout) = child.stdout.take() {
        std::thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines().flatten() {
                eprintln!("[Python stdout] {}", line);
            }
        });
    }

    // Drain stderr
    if let Some(stderr) = child.stderr.take() {
        std::thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line in reader.lines().flatten() {
                eprintln!("[Python stderr] {}", line);
            }
        });
    }

    *guard = Some(child);

    Ok(pid)
}

#[tauri::command]
fn stop_python() -> Result<(), String> {
    // First try in-memory process
    if let Ok(mut guard) = CHILD_PROCESS.lock() {
        if let Some(mut child) = guard.take() {
            let _ = child.kill();
            let _ = child.wait();
            clear_pid();
            return Ok(());
        }
    }

    // Fallback: kill from stored PID, only if it is still our Python process
    if let Some(pid) = load_pid() {
        clear_pid();
        if !is_our_python(pid) {
            return Err("No running Python process found".into());
        }

        #[cfg(windows)]
        let status = Command::new("taskkill")
            .args(["/PID", &pid.to_string(), "/T", "/F"])
            .creation_flags(0x08000000) // CREATE_NO_WINDOW
            .status();

        #[cfg(unix)]
        let status = Command::new("kill").arg("-9").arg(pid.to_string()).status();

        // Wait for the kill to finish so a following start_python doesn't race for the port
        status.map_err(|e| e.to_string())?;
        return Ok(());
    }

    Err("No running Python process found".into())
}

#[tauri::command]
fn get_python_pid() -> Option<u32> {
    if let Ok(guard) = CHILD_PROCESS.lock() {
        if let Some(child) = guard.as_ref() {
            return Some(child.id());
        }
    }
    load_pid()
}

fn find_python_exe() -> Option<PathBuf> {
    // Explicit override, e.g. a virtualenv's python during development
    if let Ok(p) = std::env::var("BLINK_PYTHON") {
        return Some(PathBuf::from(p));
    }

    let exe_name = if cfg!(windows) { "python.exe" } else { "python3" };
    let dir_name = EMBEDDED_PYTHON_DIR;

    // 1) Next to the running executable (when bundled, resources are next to exe)
    if let Ok(cur) = std::env::current_exe() {
        if let Some(parent) = cur.parent() {
            let p: PathBuf = parent.join(dir_name).join(exe_name);
            if p.exists() {
                return Some(p);
            }
            // Check in _up_ directory (NSIS/AppImage/etc specific)
            let p_up: PathBuf = parent.join("_up_").join(dir_name).join(exe_name);
            if p_up.exists() {
                return Some(p_up);
            }
        }
    }

    // 2) Current working directory (for dev mode)
    if let Ok(cur) = std::env::current_dir() {
        let candidates = [
            Some(cur.join(dir_name)),
            Some(cur.join("application").join(dir_name)),
            cur.parent().map(|p| p.join(dir_name)), // running from application/src-tauri
        ];
        for dir in candidates.into_iter().flatten() {
            let p = dir.join(exe_name);
            if p.exists() {
                return Some(p);
            }
        }
    }

    // 3) The embedded build is Windows-only; elsewhere fall back to python3 on PATH
    if cfg!(not(windows)) {
        return Some(PathBuf::from("python3"));
    }

    None
}

fn find_blink_py() -> Option<PathBuf> {
    let script_name = "blink.py";

    // 1) Next to the running executable (when bundled, resources are next to exe)
    if let Ok(cur) = std::env::current_exe() {
        if let Some(parent) = cur.parent() {
            for p in [parent.join(script_name), parent.join("_up_").join(script_name)] {
                if p.exists() {
                    return Some(p);
                }
            }
        }
    }

    // 2) Current working directory (for dev mode)
    if let Ok(cur) = std::env::current_dir() {
        let candidates = [
            Some(cur.join(script_name)),
            Some(cur.join("application").join(script_name)),
            cur.parent().map(|p| p.join(script_name)), // running from application/src-tauri
        ];
        for p in candidates.into_iter().flatten() {
            if p.exists() {
                return Some(p);
            }
        }
    }

    None
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            start_python,
            stop_python,
            get_python_pid
        ])
        .build(tauri::generate_context!())
        .expect("error while building tauri application")
        .run(|_app, event| {
            // Don't leave the Python backend (and the camera) running after the app closes
            if let tauri::RunEvent::Exit = event {
                let _ = stop_python();
            }
        });
}
