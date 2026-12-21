use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::fs;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{SystemTime, UNIX_EPOCH};
use tauri::Manager;

#[derive(Debug, thiserror::Error)]
enum AppError {
    #[error("{0}")]
    Message(String),
}

impl Serialize for AppError {
    fn serialize<S>(&self, serializer: S) -> Result<S::Ok, S::Error>
    where
        S: serde::Serializer,
    {
        serializer.serialize_str(&self.to_string())
    }
}

#[cfg_attr(feature = "bundled", allow(dead_code))]
fn looks_like_root(dir: &Path) -> bool {
    dir.join("config.toml").is_file()
        || dir.join("config.example.toml").is_file()
        || (dir.join("banner_bot").is_dir() && dir.join("desktop").is_dir())
}

// Release builds carry the bot and a starter config, and keep their files in
// the app data folder, so the exe works on its own.
#[cfg(feature = "bundled")]
const BOT_EXE: &[u8] = include_bytes!("../bin/banner-bot.exe");
#[cfg(feature = "bundled")]
const EXAMPLE_CONFIG: &str = include_str!("../../../config.example.toml");

#[cfg(feature = "bundled")]
fn project_root(app: &tauri::AppHandle) -> Result<PathBuf, AppError> {
    let dir = app
        .path()
        .app_data_dir()
        .map_err(|e| AppError::Message(format!("app data folder: {e}")))?;
    fs::create_dir_all(&dir).map_err(|e| AppError::Message(format!("app data folder: {e}")))?;
    let cfg = dir.join("config.toml");
    if !cfg.exists() {
        fs::write(&cfg, EXAMPLE_CONFIG)
            .map_err(|e| AppError::Message(format!("write config: {e}")))?;
    }
    Ok(dir)
}

/// Writes the embedded bot exe once per version and returns its path.
#[cfg(feature = "bundled")]
fn bundled_bot(root: &Path) -> Result<PathBuf, AppError> {
    use std::hash::{Hash, Hasher};
    let mut h = std::collections::hash_map::DefaultHasher::new();
    BOT_EXE.hash(&mut h);
    let name = format!("banner-bot-{:016x}.exe", h.finish());
    let dir = root.join("bin");
    let path = dir.join(&name);
    if fs::metadata(&path).map(|m| m.len() == BOT_EXE.len() as u64).unwrap_or(false) {
        return Ok(path);
    }
    fs::create_dir_all(&dir).map_err(|e| AppError::Message(format!("bot folder: {e}")))?;
    let tmp = path.with_extension("tmp");
    fs::write(&tmp, BOT_EXE).map_err(|e| AppError::Message(format!("unpack bot: {e}")))?;
    fs::rename(&tmp, &path).map_err(|e| AppError::Message(format!("unpack bot: {e}")))?;
    // old versions; ignore ones still running
    if let Ok(entries) = fs::read_dir(&dir) {
        for e in entries.flatten() {
            if e.file_name().to_string_lossy() != name.as_str() {
                let _ = fs::remove_file(e.path());
            }
        }
    }
    Ok(path)
}

#[cfg(not(feature = "bundled"))]
fn project_root(app: &tauri::AppHandle) -> Result<PathBuf, AppError> {
    let mut candidates: Vec<PathBuf> = Vec::new();

    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd.clone());
        candidates.push(cwd.join(".."));
        candidates.push(cwd.join("../.."));
        candidates.push(cwd.join("../../.."));
    }

    // desktop/src-tauri → repo root (compile-time path, great for `tauri dev`)
    if let Some(manifest_dir) = option_env!("CARGO_MANIFEST_DIR") {
        let manifest = PathBuf::from(manifest_dir);
        candidates.push(manifest.join("../.."));
        candidates.push(manifest.join(".."));
    }

    if let Ok(res) = app.path().resource_dir() {
        candidates.push(res.clone());
        if let Some(parent) = res.parent() {
            candidates.push(parent.to_path_buf());
            if let Some(grand) = parent.parent() {
                candidates.push(grand.to_path_buf());
            }
        }
    }

    for c in candidates {
        if looks_like_root(&c) {
            return Ok(c.canonicalize().unwrap_or(c));
        }
    }

    Err(AppError::Message(
        "Could not locate config.toml (expected at repo root next to desktop/)".into(),
    ))
}

fn config_path(app: &tauri::AppHandle) -> Result<PathBuf, AppError> {
    Ok(project_root(app)?.join("config.toml"))
}

#[derive(Debug, Serialize, Deserialize, Clone)]
#[serde(rename_all = "camelCase", default)]
pub struct DeskSettings {
    /// false = dry run (log only), true = really post to chat
    pub sending: bool,
    pub target_chat: String,
    pub allow_triggers_from: String,
    pub banner_speed: String,
    /// How many times each animation plays (1-5).
    pub loops: u32,
    pub cooldown_user: f64,
    pub disabled_commands: Vec<String>,
    pub log_enabled: bool,
    /// Read-only: whether a HenrikDev key is saved, and its last 4 chars.
    pub henrik_configured: bool,
    pub henrik_key_hint: String,
    /// Write-only: a newly pasted key ("" = keep current). Never sent back to the UI.
    pub henrik_api_key: String,
    pub clear_henrik_key: bool,
}

impl Default for DeskSettings {
    fn default() -> Self {
        Self {
            sending: true,
            target_chat: "all".into(),
            allow_triggers_from: "anyone".into(),
            banner_speed: "normal".into(),
            loops: 2,
            cooldown_user: 8.0,
            disabled_commands: vec![],
            log_enabled: true,
            henrik_configured: false,
            henrik_key_hint: String::new(),
            henrik_api_key: String::new(),
            clear_henrik_key: false,
        }
    }
}

fn value_bool(table: &toml::Table, key: &str, default: bool) -> bool {
    table.get(key).and_then(|v| v.as_bool()).unwrap_or(default)
}

fn value_str(table: &toml::Table, key: &str, default: &str) -> String {
    table
        .get(key)
        .and_then(|v| v.as_str())
        .unwrap_or(default)
        .to_string()
}

fn value_f64(table: &toml::Table, key: &str, default: f64) -> f64 {
    table
        .get(key)
        .and_then(|v| v.as_float().or_else(|| v.as_integer().map(|n| n as f64)))
        .unwrap_or(default)
}

fn table_of(doc: &toml::Table, name: &str) -> toml::Table {
    doc.get(name)
        .and_then(|v| v.as_table())
        .cloned()
        .unwrap_or_default()
}

fn read_doc(path: &Path) -> Result<toml::Table, AppError> {
    if !path.is_file() {
        return Ok(toml::Table::new());
    }
    let raw = fs::read_to_string(path)
        .map_err(|e| AppError::Message(format!("read config: {e}")))?;
    toml::from_str(&raw).map_err(|e| AppError::Message(format!("parse config: {e}")))
}

fn load_settings_from_toml(path: &Path) -> Result<DeskSettings, AppError> {
    let doc = read_doc(path)?;
    let bot = table_of(&doc, "bot");
    let live = table_of(&doc, "live");
    let log = table_of(&doc, "log");
    let henrik = table_of(&doc, "henrik");
    let cmds = table_of(&doc, "commands");

    let key = value_str(&henrik, "api_key", "").trim().to_string();
    let hint = if key.len() > 4 {
        format!("…{}", &key[key.len() - 4..])
    } else {
        String::new()
    };
    let disabled = cmds
        .get("disabled")
        .and_then(|v| v.as_array())
        .map(|a| {
            a.iter()
                .filter_map(|v| v.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();

    Ok(DeskSettings {
        sending: value_bool(&live, "enabled", true) && !value_bool(&live, "dry_run", false),
        target_chat: value_str(&bot, "target_chat", "all"),
        allow_triggers_from: value_str(&bot, "allow_triggers_from", "anyone"),
        banner_speed: value_str(&cmds, "banner_speed", "normal"),
        loops: cmds
            .get("loops")
            .and_then(|v| v.as_integer())
            .map(|n| n.clamp(1, 5) as u32)
            .unwrap_or(2),
        cooldown_user: value_f64(&cmds, "cooldown_user", 8.0),
        disabled_commands: disabled,
        log_enabled: value_bool(&log, "enabled", true),
        henrik_configured: !key.is_empty(),
        henrik_key_hint: hint,
        henrik_api_key: String::new(),
        clear_henrik_key: false,
    })
}

fn section<'a>(doc: &'a mut toml::Table, name: &str) -> &'a mut toml::Table {
    if !doc.contains_key(name) {
        doc.insert(name.to_string(), toml::Value::Table(toml::Table::new()));
    }
    // A hand-edited config may hold a non-table here; replace it rather than panic.
    if !doc.get(name).map(|v| v.is_table()).unwrap_or(false) {
        doc.insert(name.to_string(), toml::Value::Table(toml::Table::new()));
    }
    match doc.get_mut(name) {
        Some(toml::Value::Table(t)) => t,
        _ => unreachable!("section was just inserted as a table"),
    }
}

fn put(table: &mut toml::Table, key: &str, value: toml::Value) {
    table.insert(key.to_string(), value);
}

fn save_settings_to_toml(path: &Path, s: &DeskSettings) -> Result<(), AppError> {
    // Never overwrite a config we couldn't read: it holds the user's API key.
    let mut doc = read_doc(path).map_err(|e| {
        AppError::Message(format!("{e} (fix or delete config.toml; nothing was saved)"))
    })?;
    {
        let bot = section(&mut doc, "bot");
        put(bot, "enabled", true.into());
        put(bot, "target_chat", s.target_chat.clone().into());
        put(bot, "allow_triggers_from", s.allow_triggers_from.clone().into());
        // Settings the new effects no longer use.
        for old in ["animation_mode", "viewport_width", "fps", "loops", "line_delay_ms"] {
            bot.remove(old);
        }
    }
    {
        let live = section(&mut doc, "live");
        put(live, "enabled", true.into());
        put(live, "dry_run", (!s.sending).into());
    }
    put(section(&mut doc, "log"), "enabled", s.log_enabled.into());
    {
        let cmds = section(&mut doc, "commands");
        put(cmds, "banner_speed", s.banner_speed.clone().into());
        put(cmds, "loops", (s.loops.clamp(1, 5) as i64).into());
        put(cmds, "cooldown_user", s.cooldown_user.max(0.0).into());
        let list: Vec<toml::Value> = s
            .disabled_commands
            .iter()
            .map(|n| toml::Value::String(n.clone()))
            .collect();
        put(cmds, "disabled", toml::Value::Array(list));
    }
    {
        let henrik = section(&mut doc, "henrik");
        let pasted = s.henrik_api_key.trim();
        if s.clear_henrik_key {
            put(henrik, "api_key", "".into());
        } else if !pasted.is_empty() {
            put(henrik, "api_key", pasted.into());
        }
    }
    doc.remove("ui"); // replaced by [commands].disabled

    let body = toml::to_string_pretty(&doc)
        .map_err(|e| AppError::Message(format!("serialize config: {e}")))?;
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)
            .map_err(|e| AppError::Message(format!("create dir: {e}")))?;
    }
    // Write to a temp file then rename, so a crash mid-write can't corrupt the config.
    let tmp = path.with_extension("toml.tmp");
    fs::write(&tmp, body).map_err(|e| AppError::Message(format!("write config: {e}")))?;
    fs::rename(&tmp, path).map_err(|e| AppError::Message(format!("write config: {e}")))?;
    Ok(())
}

/// Chat commands, straight from the Python package (`py -m banner_bot commands`).
#[tauri::command]
fn list_commands(app: tauri::AppHandle) -> Result<Value, AppError> {
    let root = project_root(&app)?;
    let (bin, mut args) = resolve_python(&root)?;
    if let Some(last) = args.last_mut() {
        *last = "commands".into();
    }
    let mut cmd = Command::new(&bin);
    cmd.args(&args).current_dir(&root);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        cmd.creation_flags(0x0800_0000);
    }
    let out = cmd
        .output()
        .map_err(|e| AppError::Message(format!("list commands: {e}")))?;
    if !out.status.success() {
        return Err(AppError::Message(
            String::from_utf8_lossy(&out.stderr).trim().to_string(),
        ));
    }
    serde_json::from_slice(&out.stdout)
        .map_err(|e| AppError::Message(format!("list commands: {e}")))
}

#[tauri::command]
fn get_settings(app: tauri::AppHandle) -> Result<DeskSettings, AppError> {
    let path = config_path(&app)?;
    load_settings_from_toml(&path)
}

#[tauri::command]
fn save_settings(app: tauri::AppHandle, settings: DeskSettings) -> Result<Value, AppError> {
    let path = config_path(&app)?;
    save_settings_to_toml(&path, &settings)?;
    Ok(json!({ "ok": true, "path": path.to_string_lossy() }))
}

#[tauri::command]
fn config_location(app: tauri::AppHandle) -> Result<String, AppError> {
    Ok(config_path(&app)?.to_string_lossy().to_string())
}

#[derive(Debug, Serialize, Deserialize, Clone, Default)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeStatus {
    pub attached: bool,
    pub pid: Option<u32>,
    pub updated_at: f64,
    pub stale: bool,
    pub riot_lockfile: bool,
    /// Riot's chat is going through our proxy (Riot was started by the app).
    pub proxy_active: bool,
    /// Riot's chat is connected through the proxy.
    pub proxy_chat: bool,
    /// This PC can't resolve the proxy's chat hostname, so Riot's chat can't reach it.
    pub chat_blocked: bool,
    /// Why Riot's chat didn't get through the proxy, if the proxy saw it fail.
    pub chat_error: String,
    pub valorant_running: bool,
    /// Why the proxy launched by the app stopped, if it failed.
    pub launch_error: String,
    pub riot_session: bool,
    pub game_name: String,
    pub game_tag: String,
    pub valorant_phase: String,
    pub match_id: String,
    pub chat_ready: bool,
    pub chat_cid: String,
    pub chat_target: String,
    pub dry_run: bool,
    pub last_error: String,
    pub last_event: String,
    pub hint: String,
    pub label: String,
}

fn now_secs() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

/// Riot leaves its lockfile behind when it is killed, so check the process too.
fn riot_running() -> bool {
    let local = std::env::var_os("LOCALAPPDATA").map(PathBuf::from);
    let lockfile = local
        .map(|l| l.join("Riot Games").join("Riot Client").join("Config").join("lockfile"))
        .map(|p| p.is_file())
        .unwrap_or(false);
    lockfile && process_running("RiotClientServices.exe")
}

/// The status file of the proxy the app launched, if it is still listening. Riot
/// started any other way (Windows start-up, desktop shortcut) bypasses it, and
/// then the bot can't post in match chat.
fn read_live_proxy(root: &Path) -> Option<Value> {
    let raw = fs::read_to_string(root.join("logs").join("proxy-status.json")).ok()?;
    let v = serde_json::from_str::<Value>(&raw).ok()?;
    let port = v.get("config_port").and_then(|p| p.as_u64()).filter(|p| *p > 0 && *p < 65536)?;
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port as u16));
    std::net::TcpStream::connect_timeout(&addr, std::time::Duration::from_millis(300)).ok()?;
    Some(v)
}

/// Riot reaches the proxy through this name; it has to resolve to this PC.
const CHAT_DOMAIN: &str = "deceive-localhost.molenzwiebel.xyz";

fn chat_domain_resolves() -> bool {
    use std::net::ToSocketAddrs;
    (CHAT_DOMAIN, 443)
        .to_socket_addrs()
        .map(|mut a| a.any(|a| a.ip().is_loopback()))
        .unwrap_or(false)
}

/// CSV output because the default table cuts names off at 25 characters, which
/// hid VALORANT-Win64-Shipping.exe.
#[cfg(windows)]
fn process_running(image: &str) -> bool {
    use std::os::windows::process::CommandExt;
    Command::new("tasklist")
        .args(["/FI", &format!("IMAGENAME eq {image}"), "/NH", "/FO", "CSV"])
        .creation_flags(0x0800_0000)
        .output()
        .map(|o| String::from_utf8_lossy(&o.stdout).to_ascii_lowercase().contains(&image.to_ascii_lowercase()))
        .unwrap_or(false)
}

#[cfg(not(windows))]
fn process_running(_image: &str) -> bool {
    false
}

#[cfg(windows)]
fn pid_alive(pid: u32) -> bool {
    use std::os::windows::process::CommandExt;
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let output = Command::new("tasklist")
        .args(["/FI", &format!("PID eq {pid}"), "/NH"])
        .creation_flags(CREATE_NO_WINDOW)
        .output();
    match output {
        Ok(out) => {
            let text = String::from_utf8_lossy(&out.stdout);
            text.contains(&pid.to_string())
        }
        Err(_) => false,
    }
}

#[cfg(not(windows))]
fn pid_alive(pid: u32) -> bool {
    Path::new(&format!("/proc/{pid}")).exists()
}

fn read_pid_file(root: &Path) -> Option<u32> {
    let path = root.join("logs").join("hub.pid");
    let raw = fs::read_to_string(path).ok()?;
    raw.trim().parse().ok()
}

fn read_hub_status_file(root: &Path) -> Option<Value> {
    let path = root.join("logs").join("hub-status.json");
    let raw = fs::read_to_string(path).ok()?;
    serde_json::from_str(&raw).ok()
}

fn json_bool(v: &Value, key: &str) -> bool {
    v.get(key).and_then(|x| x.as_bool()).unwrap_or(false)
}

fn json_str(v: &Value, key: &str) -> String {
    v.get(key)
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_string()
}

fn json_f64(v: &Value, key: &str) -> f64 {
    v.get(key).and_then(|x| x.as_f64()).unwrap_or(0.0)
}

fn json_pid(v: &Value) -> Option<u32> {
    v.get("pid").and_then(|x| {
        x.as_u64()
            .map(|n| n as u32)
            .or_else(|| x.as_i64().map(|n| n as u32))
    })
}

fn build_runtime_status(root: &Path) -> RuntimeStatus {
    let file = read_hub_status_file(root);
    let pid_file = read_pid_file(root);
    let pid = file
        .as_ref()
        .and_then(json_pid)
        .or(pid_file);
    let alive = pid.map(pid_alive).unwrap_or(false);
    let updated_at = file.as_ref().map(|v| json_f64(v, "updated_at")).unwrap_or(0.0);
    let stale = alive && updated_at > 0.0 && (now_secs() - updated_at) > 12.0;
    let attached = alive && !stale;

    let mut status = RuntimeStatus {
        attached,
        pid: if alive { pid } else { None },
        updated_at,
        stale,
        riot_lockfile: riot_running(),
        ..RuntimeStatus::default()
    };
    if status.riot_lockfile {
        if let Some(p) = read_live_proxy(root) {
            status.proxy_active = true;
            status.proxy_chat = p.get("xmpp_connected").and_then(Value::as_bool).unwrap_or(false);
            status.chat_error = json_str(&p, "chat_error");
            // the proxy checked when Riot started; recheck so the warning clears once fixed
            let blocked = p.get("dns_ok").and_then(Value::as_bool) == Some(false);
            status.chat_blocked = blocked && !status.proxy_chat && !chat_domain_resolves();
        }
    }
    // checked even without Riot: the game can outlive a Riot Client crash
    status.valorant_running = process_running("VALORANT-Win64-Shipping.exe");

    // A dead hub leaves its last status file behind: only trust it while attached.
    if let Some(v) = file.as_ref().filter(|_| attached) {
        status.riot_session = json_bool(v, "riot_session");
        status.game_name = json_str(v, "game_name");
        status.game_tag = json_str(v, "game_tag");
        status.valorant_phase = json_str(v, "valorant_phase");
        status.match_id = json_str(v, "match_id");
        status.chat_ready = json_bool(v, "chat_ready");
        status.chat_cid = json_str(v, "chat_cid");
        status.chat_target = json_str(v, "chat_target");
        status.dry_run = json_bool(v, "dry_run");
        status.last_error = json_str(v, "last_error");
        status.last_event = json_str(v, "last_event");
        status.hint = json_str(v, "hint");
    } else {
        // fall back to config dry_run when hub isn't writing yet
        if let Ok(settings) = load_settings_from_toml(&root.join("config.toml")) {
            status.dry_run = !settings.sending;
        }
    }

    status.label = if !status.riot_lockfile {
        "riot offline".into()
    } else if !attached {
        "detached".into()
    } else if status.chat_ready && status.dry_run {
        "attached · dry-run".into()
    } else if status.chat_ready {
        format!("attached · {} live", if status.chat_target.is_empty() { "chat" } else { &status.chat_target })
    } else {
        format!(
            "attached · waiting for {}",
            if status.chat_target.is_empty() {
                "all/team"
            } else {
                &status.chat_target
            }
        )
    };

    if attached && !status.hint.is_empty() && status.label.starts_with("attached") {
        // keep hint separate for UI
    } else if !attached && status.hint.is_empty() {
        status.hint = if status.riot_lockfile {
            "start attach to listen for ;banner".into()
        } else {
            "launch Valorant first".into()
        };
    }

    status
}

#[cfg_attr(feature = "bundled", allow(dead_code))]
fn python_exe_from_launcher(root: &Path) -> Option<PathBuf> {
    let mut probe = Command::new("py");
    probe
        .args(["-3", "-c", "import sys; print(sys.executable)"])
        .current_dir(root);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        probe.creation_flags(0x0800_0000); // CREATE_NO_WINDOW
    }
    let output = probe.output().ok()?;
    if !output.status.success() {
        return None;
    }
    let path = String::from_utf8_lossy(&output.stdout).trim().to_string();
    if path.is_empty() {
        return None;
    }
    Some(PathBuf::from(path))
}

#[cfg_attr(feature = "bundled", allow(dead_code))]
fn windowless_python(exe: PathBuf) -> PathBuf {
    // pythonw.exe never opens a console window.
    let name = exe
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("python.exe")
        .to_ascii_lowercase();
    if name == "python.exe" {
        let mut w = exe.clone();
        w.set_file_name("pythonw.exe");
        if w.is_file() {
            return w;
        }
    }
    exe
}

#[cfg(feature = "bundled")]
fn resolve_python(root: &Path) -> Result<(PathBuf, Vec<String>), AppError> {
    Ok((bundled_bot(root)?, vec!["live".to_string()]))
}

#[cfg(not(feature = "bundled"))]
fn resolve_python(root: &Path) -> Result<(PathBuf, Vec<String>), AppError> {
    let module_args = vec![
        "-m".to_string(),
        "banner_bot".to_string(),
        "live".to_string(),
    ];

    if let Some(exe) = python_exe_from_launcher(root) {
        return Ok((windowless_python(exe), module_args));
    }

    // Fallbacks when `py` launcher is missing.
    for bin in ["pythonw", "python", "python3"] {
        let mut probe = Command::new(bin);
        probe.arg("--version").current_dir(root);
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            probe.creation_flags(0x0800_0000);
        }
        if probe.output().map(|o| o.status.success()).unwrap_or(false) {
            return Ok((PathBuf::from(bin), module_args));
        }
    }
    Err(AppError::Message(
        "Python not found (tried py -3, pythonw, python)".into(),
    ))
}

/// The proxy the app last launched, and why it failed if it did.
#[derive(Default)]
struct ProxyProcess(std::sync::Mutex<(Option<std::process::Child>, String)>);

/// A proxy that exits with an error never starts Riot; say why instead of
/// leaving the app waiting for it.
fn proxy_failure(app: &tauri::AppHandle, logs: &Path) -> String {
    let state = app.state::<ProxyProcess>();
    let Ok(mut guard) = state.0.lock() else {
        return String::new();
    };
    let (child, error) = &mut *guard;
    if let Some(code) = child.as_mut().and_then(|c| c.try_wait().ok().flatten()) {
        *child = None;
        if !code.success() {
            *error = failure_reason(&log_tail(&logs.join("proxy.err.log")));
        }
    }
    error.clone()
}

/// The proxy's last error line, put plainly.
fn failure_reason(tail: &str) -> String {
    match tail.strip_prefix("proxy stopped: ") {
        Some(reason) => reason.to_string(),
        None if tail.starts_with("no output") => {
            "the proxy closed without an error; antivirus may have blocked banner-bot".into()
        }
        None => tail.to_string(),
    }
}

#[tauri::command]
fn get_runtime_status(app: tauri::AppHandle) -> Result<RuntimeStatus, AppError> {
    let root = project_root(&app)?;
    let mut status = build_runtime_status(&root);
    status.launch_error = proxy_failure(&app, &root.join("logs"));
    Ok(status)
}

#[tauri::command]
fn start_hub(app: tauri::AppHandle) -> Result<RuntimeStatus, AppError> {
    let root = project_root(&app)?;
    let current = build_runtime_status(&root);
    if current.attached {
        return Ok(current);
    }

    // Re-saving forces [live].enabled = true so the hub doesn't refuse to start.
    let cfg = root.join("config.toml");
    if let Ok(settings) = load_settings_from_toml(&cfg) {
        let _ = save_settings_to_toml(&cfg, &settings);
    }

    let logs = root.join("logs");
    fs::create_dir_all(&logs).map_err(|e| AppError::Message(format!("logs dir: {e}")))?;
    let out_path = logs.join("hub.out.log");
    let err_path = logs.join("hub.err.log");
    let out = fs::File::create(&out_path)
        .map_err(|e| AppError::Message(format!("hub.out.log: {e}")))?;
    let err = fs::File::create(&err_path)
        .map_err(|e| AppError::Message(format!("hub.err.log: {e}")))?;

    let (bin, args) = resolve_python(&root)?;
    let mut cmd = Command::new(&bin);
    cmd.args(&args)
        .current_dir(&root)
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONUTF8", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::from(out))
        .stderr(Stdio::from(err));

    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        // CREATE_NO_WINDOW only — DETACHED_PROCESS + py.exe often still flashes a console.
        cmd.creation_flags(0x0800_0000);
    }

    let mut child = cmd.spawn().map_err(|e| {
        AppError::Message(format!(
            "failed to start bot ({}): {e}",
            bin.display()
        ))
    })?;

    // Brief wait so pid/status files appear, and so an instant crash is reported.
    std::thread::sleep(std::time::Duration::from_millis(900));
    if let Ok(Some(code)) = child.try_wait() {
        return Err(AppError::Message(format!(
            "bot exited ({code}): {}",
            log_tail(&err_path)
        )));
    }
    Ok(build_runtime_status(&root))
}

#[tauri::command]
fn stop_hub(app: tauri::AppHandle) -> Result<RuntimeStatus, AppError> {
    let root = project_root(&app)?;
    let status = build_runtime_status(&root);
    if let Some(pid) = status.pid {
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            let _ = Command::new("taskkill")
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .creation_flags(0x0800_0000)
                .output();
        }
        #[cfg(not(windows))]
        {
            let _ = Command::new("kill").args(["-TERM", &pid.to_string()]).output();
        }
    }
    let _ = fs::remove_file(root.join("logs").join("hub.pid"));
    let _ = fs::remove_file(root.join("logs").join("hub-status.json"));
    std::thread::sleep(std::time::Duration::from_millis(300));
    Ok(build_runtime_status(&root))
}

/// Point the chat hostname at this PC in the hosts file. Windows shows its own
/// admin prompt; nothing changes if the user declines.
#[tauri::command]
fn fix_chat_dns() -> Result<bool, AppError> {
    if chat_domain_resolves() {
        return Ok(true);
    }
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        let script = hosts_fix_script("\"$env:SystemRoot\\System32\\drivers\\etc\\hosts\"");
        let encoded = base64_utf16le(&script);
        let outer = format!(
            "Start-Process powershell -Verb RunAs -Wait -WindowStyle Hidden \
             -ArgumentList '-NoProfile','-EncodedCommand','{encoded}'"
        );
        let out = Command::new("powershell")
            .args(["-NoProfile", "-Command", &outer])
            .creation_flags(0x0800_0000)
            .output()
            .map_err(|e| AppError::Message(format!("powershell: {e}")))?;
        if !out.status.success() {
            return Err(AppError::Message("admin permission was declined".into()));
        }
    }
    Ok(chat_domain_resolves())
}

/// Adds the hosts line once (no duplicate on a second run) and flushes the DNS cache.
#[cfg_attr(not(windows), allow(dead_code))]
fn hosts_fix_script(hosts: &str) -> String {
    format!(
        "$h = {hosts}; \
         if (-not (Select-String -Path $h -Pattern '^\\s*127\\.0\\.0\\.1\\s+{d}' -Quiet)) {{ \
           Add-Content -Path $h -Value \"`r`n127.0.0.1 {d}\" }}; \
         ipconfig /flushdns | Out-Null; exit 0",
        d = CHAT_DOMAIN
    )
}

/// PowerShell's -EncodedCommand takes base64 of UTF-16LE text.
#[cfg_attr(not(windows), allow(dead_code))]
fn base64_utf16le(text: &str) -> String {
    const T: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let bytes: Vec<u8> = text.encode_utf16().flat_map(|u| u.to_le_bytes()).collect();
    let mut out = String::with_capacity(bytes.len().div_ceil(3) * 4);
    for c in bytes.chunks(3) {
        let n = (c[0] as u32) << 16 | (*c.get(1).unwrap_or(&0) as u32) << 8 | *c.get(2).unwrap_or(&0) as u32;
        for i in 0..4 {
            if i <= c.len() {
                out.push(T[(n >> (18 - 6 * i) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

/// Games that restarting the Riot Client would close or disconnect.
const RIOT_GAMES: [(&str, &str); 5] = [
    ("VALORANT-Win64-Shipping.exe", "valorant"),
    ("VALORANT.exe", "valorant"),
    ("LeagueClient.exe", "league of legends"),
    ("League of Legends.exe", "league of legends"),
    ("LoR.exe", "legends of runeterra"),
];

/// The Riot game running right now, or "". Asked just before an automatic restart.
#[tauri::command(async)]
fn running_riot_game() -> String {
    RIOT_GAMES
        .iter()
        .find(|(image, _)| process_running(image))
        .map(|(_, name)| name.to_string())
        .unwrap_or_default()
}

#[tauri::command]
fn launch_valorant(app: tauri::AppHandle) -> Result<String, AppError> {
    let root = project_root(&app)?;
    let logs = root.join("logs");
    fs::create_dir_all(&logs).map_err(|e| AppError::Message(format!("logs dir: {e}")))?;
    let out = fs::File::create(logs.join("proxy.out.log"))
        .map_err(|e| AppError::Message(format!("proxy.out.log: {e}")))?;
    let err = fs::File::create(logs.join("proxy.err.log"))
        .map_err(|e| AppError::Message(format!("proxy.err.log: {e}")))?;

    let (bin, mut args) = resolve_python(&root)?;
    // resolve_python returns [..., "-m", "banner_bot", "live", ...]; swap subcommand to proxy --launch
    if let Some(pos) = args.iter().position(|a| a == "live") {
        args.truncate(pos);
    }
    args.push("proxy".into());
    args.push("--launch".into());

    let mut cmd = Command::new(&bin);
    cmd.args(&args)
        .current_dir(&root)
        .env("PYTHONUNBUFFERED", "1")
        .env("PYTHONUTF8", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::from(out))
        .stderr(Stdio::from(err));

    let state = app.state::<ProxyProcess>();
    if let Ok(mut guard) = state.0.lock() {
        *guard = (None, String::new());
    }
    let mut child = spawn_detached(&mut cmd).map_err(|e| {
        AppError::Message(format!(
            "couldn't start the proxy: {e} (antivirus may have blocked {})",
            bin.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default()
        ))
    })?;
    std::thread::sleep(std::time::Duration::from_millis(900));
    if let Ok(Some(code)) = child.try_wait() {
        if let Ok(mut guard) = state.0.lock() {
            guard.0 = Some(child);
        }
        let reason = proxy_failure(&app, &logs);
        return Err(AppError::Message(if reason.is_empty() { format!("proxy exited ({code})") } else { reason }));
    }
    if let Ok(mut guard) = state.0.lock() {
        guard.0 = Some(child);
    }

    Ok("launching valorant via proxy…".into())
}

/// Last meaningful line of a log, for short error messages.
fn log_tail(path: &Path) -> String {
    fs::read_to_string(path)
        .ok()
        .and_then(|t| {
            t.lines()
                .rev()
                .map(str::trim)
                .find(|l| !l.is_empty())
                .map(|l| l.chars().take(160).collect())
        })
        .unwrap_or_else(|| "no output (see logs/)".into())
}

/// Start without a console window and outside the app's job object, so the
/// proxy (and the Riot Client it starts) outlive an app restart or close.
fn spawn_detached(cmd: &mut Command) -> std::io::Result<std::process::Child> {
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x0100_0000;
        cmd.creation_flags(CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB);
        if let Ok(child) = cmd.spawn() {
            return Ok(child);
        }
        cmd.creation_flags(CREATE_NO_WINDOW); // job forbids breakaway
    }
    cmd.spawn()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    tauri::Builder::default()
        .manage(ProxyProcess::default())
        .plugin(tauri_plugin_opener::init())
        .invoke_handler(tauri::generate_handler![
            get_settings,
            save_settings,
            config_location,
            get_runtime_status,
            start_hub,
            stop_hub,
            launch_valorant,
            running_riot_game,
            fix_chat_dns,
            list_commands
        ])
        .run(tauri::generate_context!())
        .expect("error while running tauri application");
}
#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn key_is_write_only_and_kept_on_resave() {
        let dir = std::env::temp_dir().join(format!("ledcfg-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.toml");
        fs::write(&path, "[henrik]\napi_key = \"\"\nregion = \"na\"\n[bot]\nfps = 8\n").unwrap();

        let mut s = load_settings_from_toml(&path).unwrap();
        assert!(!s.henrik_configured);
        s.henrik_api_key = "  test-key-abcd-1234  ".into();
        s.disabled_commands = vec!["skull".into()];
        s.sending = true;
        save_settings_to_toml(&path, &s).unwrap();

        let back = load_settings_from_toml(&path).unwrap();
        assert!(back.henrik_configured);
        assert_eq!(back.henrik_key_hint, "…1234");
        assert!(back.henrik_api_key.is_empty(), "key must never be sent back to the UI");
        assert_eq!(back.disabled_commands, vec!["skull".to_string()]);
        assert!(back.sending);

        // Saving again without a pasted key keeps the stored one.
        save_settings_to_toml(&path, &back).unwrap();
        let raw = fs::read_to_string(&path).unwrap();
        assert!(raw.contains("test-key-abcd-1234") && raw.contains("region = \"na\"") && !raw.contains("fps"));

        let mut clr = load_settings_from_toml(&path).unwrap();
        clr.clear_henrik_key = true;
        save_settings_to_toml(&path, &clr).unwrap();
        assert!(!load_settings_from_toml(&path).unwrap().henrik_configured);
        let _ = fs::remove_dir_all(&dir);
    }
}

#[cfg(test)]
mod safety_tests {
    use super::*;

    #[test]
    fn unreadable_config_is_never_overwritten() {
        let dir = std::env::temp_dir().join(format!("ledbad-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.toml");
        let broken = "[henrik]\napi_key = \"KEEP-ME\"\n[[[oops";
        fs::write(&path, broken).unwrap();
        assert!(save_settings_to_toml(&path, &DeskSettings::default()).is_err());
        assert_eq!(fs::read_to_string(&path).unwrap(), broken);
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn non_table_section_is_replaced_not_panicking() {
        let mut doc: toml::Table = toml::from_str("commands = 3").unwrap();
        section(&mut doc, "commands").insert("x".into(), 1.into());
        assert!(doc["commands"].is_table());
    }
}

#[cfg(test)]
mod proxy_tests {
    use super::*;

    #[test]
    fn proxy_failure_is_put_plainly() {
        let dir = std::env::temp_dir().join(format!("vc-tail-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        let log = dir.join("proxy.err.log");
        fs::write(&log, "Traceback (most recent call last):\n  ...\nFileNotFoundError: x\nproxy stopped: couldn't find the Riot Client\n\n").unwrap();
        assert_eq!(failure_reason(&log_tail(&log)), "couldn't find the Riot Client");
        fs::write(&log, "").unwrap();
        assert!(failure_reason(&log_tail(&log)).contains("antivirus"));
        assert_eq!(failure_reason("OSError: boom"), "OSError: boom");
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn base64_matches_powershell() {
        // [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes("hi!"))
        assert_eq!(base64_utf16le("hi!"), "aABpACEA");
        assert_eq!(base64_utf16le("ab"), "YQBiAA==");
    }

    #[cfg(windows)]
    #[test]
    fn sees_processes_with_long_names() {
        let name = format!("LEDTEST-Win64-Shipping-{}.exe", std::process::id());
        let exe = std::env::temp_dir().join(&name);
        fs::copy(r"C:\Windows\System32\PING.EXE", &exe).unwrap();
        assert!(!process_running(&name));
        let mut child = Command::new(&exe)
            .args(["-n", "30", "127.0.0.1"])
            .stdout(Stdio::null())
            .spawn()
            .unwrap();
        let seen = process_running(&name);
        let _ = child.kill();
        let _ = child.wait();
        let _ = fs::remove_file(&exe);
        assert!(seen);
    }

    #[cfg(windows)]
    #[test]
    fn hosts_fix_adds_the_line_once() {
        let file = std::env::temp_dir().join(format!("ledhosts-{}", std::process::id()));
        fs::write(&file, "# sample hosts\r\n127.0.0.1 localhost").unwrap();
        let script = hosts_fix_script(&format!("'{}'", file.display()));
        for _ in 0..2 {
            let ok = Command::new("powershell")
                .args(["-NoProfile", "-EncodedCommand", &base64_utf16le(&script)])
                .status()
                .unwrap()
                .success();
            assert!(ok);
        }
        let text = fs::read_to_string(&file).unwrap();
        assert_eq!(text.matches(&format!("127.0.0.1 {CHAT_DOMAIN}")).count(), 1, "{text}");
        assert!(text.starts_with("# sample hosts"));
        let _ = fs::remove_file(&file);
    }

    #[test]
    fn proxy_active_only_when_its_port_listens() {
        let root = std::env::temp_dir().join(format!("ledproxy-{}", std::process::id()));
        fs::create_dir_all(root.join("logs")).unwrap();
        assert!(!read_live_proxy(&root).is_some(), "no status file = not active");

        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let status = root.join("logs").join("proxy-status.json");
        fs::write(&status, format!("{{\"config_port\": {port}}}")).unwrap();
        assert!(read_live_proxy(&root).is_some(), "listening port = active");

        drop(listener);
        assert!(!read_live_proxy(&root).is_some(), "stale file from a dead proxy = not active");
        fs::write(&status, "not json").unwrap();
        assert!(!read_live_proxy(&root).is_some());
        let _ = fs::remove_dir_all(&root);
    }
}
