// Only trusted local controls may start this child. Chat has no process IPC.
use super::{local_control, AppHandle, AppState, Emitter, Manager, Mutex, WebviewWindow};
use std::io::{BufRead, BufReader, Write};
use std::process::{Command, Stdio};
use std::time::Duration;

const PHASES: &[&str] = &[
    "pipe_ready",
    "audio_start",
    "settings_start",
    "lease_start",
    "wake_start",
    "mic_start",
    "audio_error",
    "listening",
    "off",
    "thinking",
    "looking",
    "review",
    "approval",
    "speaking",
    "connecting",
    "error",
    "settings_error",
    "setup_error",
    "lease_error",
    "turn_busy_error",
    "wake_error",
    "mic_error",
    "transcription_error",
    "request_error",
    "speech_error",
];

fn terminal_phase(phase: &str) -> bool {
    phase.ends_with("_error") || phase == "off"
}

#[derive(Default)]
pub struct Listener(Mutex<Option<(u32, std::process::ChildStdin)>>);

fn session(app: &AppHandle) -> Option<String> {
    let origin = app.state::<AppState>().origin.clone();
    let chat = app.get_webview_window("chat")?;
    chat.cookies_for_url(origin)
        .ok()?
        .into_iter()
        .find(|c| c.name() == "session" && !c.value().is_empty())
        .map(|c| c.value().to_owned())
}

fn emit(app: &AppHandle, phase: &str) {
    for label in ["launcher", "settings", "speech"] {
        let _ = app.emit_to(label, "native-voice", phase);
    }
}

pub fn stop(app: &AppHandle) {
    app.state::<Listener>().0.lock().unwrap().take();
    emit(app, "off");
}

#[tauri::command]
pub async fn background_voice(
    window: WebviewWindow,
    app: AppHandle,
    enabled: bool,
    control: bool,
    desktop: bool,
    planning: Option<bool>,
) -> Result<(), String> {
    local_control(&window)?;
    if !enabled {
        stop(&app);
        return Ok(());
    }
    let control = control && desktop;
    let cookie = session(&app).ok_or("Sign in to Kbot first.")?;
    let state = app.state::<Listener>();
    let mut guard = state.0.lock().unwrap();
    let path = app.path().resource_dir().map_err(|e| e.to_string())?;
    let mut command = Command::new(path.join("voice").join("kbot-worker.exe"));
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    let mut child = command
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| "Voice component unavailable. Reinstall Kbot.")?;
    let mut input = child.stdin.take().unwrap();
    let output = child.stdout.take().unwrap();
    let origin = app.state::<AppState>().origin.origin();
    let origin = origin.ascii_serialization();
    let data = serde_json::json!({
        "origin": origin, "session": cookie, "control": control, "desktop": desktop,
        "planning": control && planning.unwrap_or(false),
    });
    // Match the bounded reader in kbot_worker.py, including the newline.
    let frame = format!("{data}\n");
    if frame.len() > 8192 || input.write_all(frame.as_bytes()).is_err() {
        let _ = child.kill();
        let _ = child.wait();
        return Err("Voice could not start.".into());
    }
    let id = child.id();
    // Swap only after startup succeeded. Dropping the old stdin signals
    // shutdown. Its monitor checks the PID before forwarding any more events.
    *guard = Some((id, input));
    let mode = match (desktop, control) {
        (true, true) => "control",
        (true, false) => "review",
        _ => "chat",
    };
    for label in ["launcher", "settings", "speech"] {
        let _ = app.emit_to(label, "native-mode", mode);
    }
    emit(&app, "connecting");
    drop(guard);
    let app = app.clone();
    std::thread::spawn(move || {
        let (send, events) = std::sync::mpsc::channel();
        let reader = std::thread::spawn(move || {
            for line in BufReader::new(output).lines().map_while(Result::ok) {
                if send.send(line).is_err() {
                    break;
                }
            }
        });
        let mut terminal = "error".to_owned();
        let started = std::time::Instant::now();
        let mut ready = false;
        let mut stage = "connecting".to_owned();
        loop {
            let valid = session(&app).as_ref() == Some(&cookie);
            let state = app.state::<Listener>();
            let mut slot = state.0.lock().unwrap();
            if slot.as_ref().is_some_and(|(pid, _)| *pid != id) {
                let _ = child.kill();
                break;
            }
            if slot.is_none() {
                break;
            }
            if !valid {
                slot.take();
                emit(&app, "session_error");
                break;
            }
            if let Ok(Some(_)) = child.try_wait() {
                // A startup failure can exit before the first poll.
                // Drain the pipe before selecting the terminal status.
                let _ = reader.join();
                let mut reason = terminal;
                for phase in events.try_iter() {
                    if PHASES.contains(&phase.as_str()) && terminal_phase(&phase) {
                        reason = phase;
                    }
                }
                slot.take();
                emit(&app, &reason);
                break;
            }
            for phase in events.try_iter() {
                if let Some(state) = phase.strip_prefix("watch:") {
                    if control && ready && matches!(state, "on" | "off" | "changed" | "cloud") {
                        let _ = app.emit_to("launcher", "watch-state", state);
                    }
                    continue;
                }
                if let Some(frame) = phase.strip_prefix("caption:") {
                    if !desktop || !ready || frame.len() > 32768 {
                        continue;
                    }
                    if let Ok(text) = serde_json::from_str::<String>(frame) {
                        let _ = app.emit_to("speech", "spoken-reply", text);
                    }
                    continue;
                }
                if PHASES.contains(&phase.as_str()) {
                    if terminal_phase(&phase) {
                        terminal = phase;
                    } else {
                        if !ready {
                            ready = phase == "listening";
                            stage.clone_from(&phase);
                            eprintln!("Kbot voice {:?}: {phase}", started.elapsed());
                        }
                        emit(&app, &phase);
                    }
                }
            }
            if !ready && started.elapsed() >= Duration::from_secs(30) {
                slot.take();
                let _ = child.kill();
                if terminal == "error" {
                    terminal = format!("{stage}_timeout_error");
                }
                emit(&app, &terminal);
                break;
            }
            drop(slot);
            std::thread::sleep(Duration::from_millis(120));
        }
        // Stop or sign-out may arrive before the worker starts watching stdin.
        if !ready {
            let _ = child.kill();
        }
        let _ = child.wait();
    });
    Ok(())
}
