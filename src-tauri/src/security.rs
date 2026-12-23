//! Security & Access Control helpers matching `src/backend/security.py`.
//! Provides CSPRNG session tokens, canonical path validation, symlink/reparse
//! checks, native-dialog path approval, download metadata allowlisting,
//! Steam launch URL validation, and SSRF URL filtering.

use crate::config::{get_home_dir, ConfigManager};
use serde_json::{Map, Value};
use std::collections::HashSet;
use std::fs;
use std::io::ErrorKind;
use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, ToSocketAddrs};
use std::path::{Component, Path, PathBuf};
use std::sync::Mutex;

#[cfg(target_os = "windows")]
use std::os::windows::fs::MetadataExt;

#[cfg(target_os = "windows")]
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;

const ALLOWED_DOWNLOAD_META_KEYS: &[&str] = &[
    "game_id",
    "title",
    "version",
    "type",
    "part_index",
    "total_parts",
    "is_fh2",
    "host",
    "origin_url",
    "auto_extract",
    "auto_delete_archive",
    "extract_dir",
];

/// Generates a cryptographically random 256-bit hex token (64 lowercase chars).
pub fn generate_api_token() -> String {
    let mut bytes = [0u8; 32];
    fill_random_bytes(&mut bytes);
    let mut out = String::with_capacity(64);
    for b in bytes {
        out.push_str(&format!("{:02x}", b));
    }
    out
}

#[cfg(target_os = "windows")]
fn fill_random_bytes(buf: &mut [u8]) {
    const BCRYPT_USE_SYSTEM_PREFERRED_RNG: u32 = 0x0000_0002;
    #[link(name = "bcrypt")]
    extern "system" {
        fn BCryptGenRandom(
            h_algorithm: *mut core::ffi::c_void,
            pb_buffer: *mut u8,
            cb_buffer: u32,
            dw_flags: u32,
        ) -> i32;
    }

    let status = unsafe {
        BCryptGenRandom(
            std::ptr::null_mut(),
            buf.as_mut_ptr(),
            buf.len() as u32,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    };
    if status != 0 {
        panic!("BCryptGenRandom failed with NTSTATUS {:#x}", status);
    }
}

#[cfg(not(target_os = "windows"))]
fn fill_random_bytes(buf: &mut [u8]) {
    use std::io::Read;
    let mut f = fs::File::open("/dev/urandom").expect("failed to open /dev/urandom");
    f.read_exact(buf).expect("failed to read random bytes");
}

/// Rejects empty strings, NUL bytes, UNC network paths, and Windows device namespaces.
pub fn has_raw_unc_or_device_prefix(path: &str) -> bool {
    if path.contains('\0') {
        return true;
    }
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return true;
    }
    let norm_slashes = trimmed.replace('/', "\\");
    norm_slashes.starts_with("\\\\")
}

fn lexically_normalize(path: &Path) -> PathBuf {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .unwrap_or_else(|_| PathBuf::from("."))
            .join(path)
    };

    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::Prefix(p) => out.push(p.as_os_str()),
            Component::RootDir => out.push(comp.as_os_str()),
            Component::CurDir => {}
            Component::ParentDir => {
                if !matches!(
                    out.components().next_back(),
                    Some(Component::Prefix(_)) | Some(Component::RootDir) | None
                ) {
                    out.pop();
                }
            }
            Component::Normal(c) => out.push(c),
        }
    }
    out
}

fn strip_verbatim_prefix(path: &Path) -> Result<PathBuf, String> {
    let s = path.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        let _ = rest;
        return Err("Resolved path uses unsupported UNC or device prefix".to_string());
    }
    if let Some(rest) = s.strip_prefix(r"\\?\") {
        if rest.starts_with('\\') {
            return Err("Resolved path uses unsupported UNC or device prefix".to_string());
        }
        return Ok(PathBuf::from(rest));
    }
    Ok(path.to_path_buf())
}

/// Returns true if `path` or any existing ancestor is a symlink or Windows
/// reparse point (e.g. NTFS junction). Fails closed on unexpected metadata errors.
pub fn has_symlink_or_reparse(path: &str) -> bool {
    if has_raw_unc_or_device_prefix(path) {
        return true;
    }

    let mut cur = lexically_normalize(Path::new(path.trim()));
    loop {
        match fs::symlink_metadata(&cur) {
            Ok(meta) => {
                if meta.file_type().is_symlink() {
                    return true;
                }
                #[cfg(target_os = "windows")]
                {
                    if (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
                        return true;
                    }
                }
            }
            Err(e) => {
                if e.kind() != ErrorKind::NotFound {
                    return true;
                }
            }
        }

        match cur.parent() {
            Some(parent) if parent != cur => cur = parent.to_path_buf(),
            _ => break,
        }
    }
    false
}

/// Validates path syntax and resolves canonical realpath without following
/// traversal tricks. Non-existent trailing segments are normalized and joined
/// onto the deepest existing canonical ancestor (matching Python `os.path.realpath`).
pub fn canonicalize_path(path: &str) -> Result<PathBuf, String> {
    if has_raw_unc_or_device_prefix(path) {
        return Err("Invalid or unsupported path prefix".to_string());
    }

    let normalized = lexically_normalize(Path::new(path.trim()));
    let mut existing = normalized.clone();
    let mut tail: Vec<std::ffi::OsString> = Vec::new();

    while !existing.exists() {
        let Some(name) = existing.file_name().map(|n| n.to_os_string()) else {
            break;
        };
        let Some(parent) = existing.parent() else {
            break;
        };
        if parent == existing {
            break;
        }
        tail.push(name);
        existing = parent.to_path_buf();
    }

    let mut resolved = if existing.exists() {
        let canon = fs::canonicalize(&existing).map_err(|e| format!("Invalid path: {}", e))?;
        strip_verbatim_prefix(&canon)?
    } else {
        existing
    };

    for segment in tail.into_iter().rev() {
        resolved.push(segment);
    }

    let res_str = resolved.to_string_lossy();
    if res_str.replace('/', "\\").starts_with("\\\\") {
        return Err("Resolved path uses unsupported UNC or device prefix".to_string());
    }

    Ok(resolved)
}

fn norm_cmp(path: &Path) -> String {
    let s = path.to_string_lossy();
    #[cfg(target_os = "windows")]
    {
        s.replace('/', "\\")
            .trim_end_matches('\\')
            .to_ascii_lowercase()
    }
    #[cfg(not(target_os = "windows"))]
    {
        let trimmed = s.trim_end_matches('/');
        if trimmed.is_empty() && s.starts_with('/') {
            "/".to_string()
        } else {
            trimmed.to_string()
        }
    }
}

/// Checks whether canonical `target` resides inside canonical `root` with a
/// strict path-separator boundary (so `D:\Games2` is not inside `D:\Games`).
pub fn is_within_root(target: &str, root: &str, require_subdir: bool) -> bool {
    let Ok(t_canon) = canonicalize_path(target) else {
        return false;
    };
    let Ok(r_canon) = canonicalize_path(root) else {
        return false;
    };

    let t_cmp = norm_cmp(&t_canon);
    let r_cmp = norm_cmp(&r_canon);
    if t_cmp.is_empty() || r_cmp.is_empty() {
        return false;
    }

    if t_cmp == r_cmp {
        return !require_subdir;
    }

    #[cfg(target_os = "windows")]
    {
        let prefix = format!("{}\\", r_cmp);
        t_cmp.starts_with(&prefix)
    }
    #[cfg(not(target_os = "windows"))]
    {
        let prefix = if r_cmp == "/" {
            "/".to_string()
        } else {
            format!("{}/", r_cmp)
        };
        t_cmp.starts_with(&prefix)
    }
}

fn is_drive_root_or_bare(canon: &Path) -> bool {
    if canon.parent().is_none() {
        return true;
    }
    let s = canon.to_string_lossy();
    let trimmed = s.trim_end_matches(['\\', '/']);
    #[cfg(target_os = "windows")]
    {
        let b = trimmed.as_bytes();
        if trimmed.is_empty() || (b.len() == 2 && b[0].is_ascii_alphabetic() && b[1] == b':') {
            return true;
        }
        if s.trim_end_matches(['\\', '/']).len() <= 3 && b.len() >= 2 && b[1] == b':' {
            return true;
        }
        // Any path with no path component beyond root
        if canon.components().all(|c| matches!(c, Component::Prefix(_) | Component::RootDir)) {
            return true;
        }
    }
    #[cfg(not(target_os = "windows"))]
    {
        if trimmed.is_empty() || trimmed == "/" {
            return true;
        }
    }
    false
}

/// Returns true for drive roots, Windows/Program system folders, user profile
/// root, top-level Desktop/Documents/Downloads/AppData exact folders, and
/// Startup folders.
pub fn is_dangerous_system_path(path: &str) -> bool {
    if has_raw_unc_or_device_prefix(path) {
        return true;
    }
    let Ok(canon) = canonicalize_path(path) else {
        return true;
    };
    let norm = norm_cmp(&canon);
    if norm.is_empty() {
        return true;
    }
    if is_drive_root_or_bare(&canon) {
        return true;
    }

    let canon_str = canon.to_string_lossy().to_string();

    #[cfg(target_os = "windows")]
    {
        let sys_drive = std::env::var("SystemDrive")
            .ok()
            .filter(|v| !v.trim().is_empty())
            .unwrap_or_else(|| {
                if canon_str.len() >= 2 && canon_str.as_bytes()[1] == b':' {
                    canon_str[..2].to_string()
                } else {
                    "C:".to_string()
                }
            })
            .trim_end_matches(['\\', '/'])
            .to_string();

        let win_dir = std::env::var("SystemRoot")
            .or_else(|_| std::env::var("WINDIR"))
            .unwrap_or_else(|_| format!(r"{}\Windows", sys_drive));
        let pf_dir =
            std::env::var("ProgramFiles").unwrap_or_else(|_| format!(r"{}\Program Files", sys_drive));
        let pf86_dir = std::env::var("ProgramFiles(x86)")
            .unwrap_or_else(|_| format!(r"{}\Program Files (x86)", sys_drive));
        let pd_dir =
            std::env::var("ProgramData").unwrap_or_else(|_| format!(r"{}\ProgramData", sys_drive));
        let appdata = std::env::var("APPDATA").unwrap_or_else(|_| {
            get_home_dir()
                .join("AppData")
                .join("Roaming")
                .to_string_lossy()
                .to_string()
        });
        let user_startup = Path::new(&appdata)
            .join("Microsoft")
            .join("Windows")
            .join("Start Menu")
            .join("Programs")
            .join("Startup")
            .to_string_lossy()
            .to_string();
        let all_startup = Path::new(&pd_dir)
            .join("Microsoft")
            .join("Windows")
            .join("Start Menu")
            .join("Programs")
            .join("Startup")
            .to_string_lossy()
            .to_string();

        for blocked in [
            win_dir,
            pf_dir,
            pf86_dir,
            pd_dir,
            user_startup,
            all_startup,
        ] {
            if !blocked.is_empty() && is_within_root(&canon_str, &blocked, false) {
                return true;
            }
        }
    }

    #[cfg(not(target_os = "windows"))]
    {
        for blocked in [
            "/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/sbin", "/sys",
            "/usr",
        ] {
            if is_within_root(&canon_str, blocked, false) {
                return true;
            }
        }
    }

    let norm_fwd = norm.replace('\\', "/");
    if norm_fwd.contains("/start menu/programs/startup") {
        return true;
    }

    let home = get_home_dir();
    let mut exact_blocked: HashSet<String> = HashSet::new();
    if let Ok(hc) = canonicalize_path(&home.to_string_lossy()) {
        exact_blocked.insert(norm_cmp(&hc));
    } else {
        exact_blocked.insert(norm_cmp(&home));
    }

    #[cfg(target_os = "windows")]
    {
        let sys_drive = std::env::var("SystemDrive")
            .unwrap_or_else(|_| "C:".to_string())
            .trim_end_matches(['\\', '/'])
            .to_string();
        let users_root = PathBuf::from(format!(r"{}\Users", sys_drive));
        if let Ok(uc) = canonicalize_path(&users_root.to_string_lossy()) {
            exact_blocked.insert(norm_cmp(&uc));
        } else {
            exact_blocked.insert(norm_cmp(&users_root));
        }
        for sub in [
            PathBuf::from("Desktop"),
            PathBuf::from("Documents"),
            PathBuf::from("Downloads"),
            PathBuf::from("AppData"),
            PathBuf::from("AppData").join("Roaming"),
            PathBuf::from("AppData").join("Local"),
        ] {
            let full = home.join(sub);
            if let Ok(fc) = canonicalize_path(&full.to_string_lossy()) {
                exact_blocked.insert(norm_cmp(&fc));
            } else {
                exact_blocked.insert(norm_cmp(&full));
            }
        }
    }

    exact_blocked.contains(&norm)
}

#[derive(Default)]
struct ApprovedPathsInner {
    dirs: HashSet<PathBuf>,
    files: HashSet<String>,
}

/// Thread-safe registry of canonical directories/files approved via native OS file dialogs.
#[derive(Default)]
pub struct ApprovedPathRegistry {
    inner: Mutex<ApprovedPathsInner>,
}

impl ApprovedPathRegistry {
    pub fn add(&self, path: &str, kind: &str) -> Result<String, String> {
        if path.trim().is_empty() {
            return Err("Missing path".to_string());
        }
        if is_dangerous_system_path(path) {
            return Err("Cannot approve protected system or user root directory".to_string());
        }
        if has_symlink_or_reparse(path) {
            return Err("Cannot approve symlink or reparse-point path".to_string());
        }
        let canon = canonicalize_path(path)?;
        let canon_str = canon.to_string_lossy().to_string();
        let mut guard = self.inner.lock().unwrap();
        if kind.trim().eq_ignore_ascii_case("file") {
            guard.files.insert(norm_cmp(&canon));
        } else {
            guard.dirs.insert(canon);
        }
        Ok(canon_str)
    }

    pub fn get_dirs(&self) -> Vec<PathBuf> {
        self.inner.lock().unwrap().dirs.iter().cloned().collect()
    }

    pub fn is_approved_file(&self, path: &str) -> bool {
        let Ok(canon) = canonicalize_path(path) else {
            return false;
        };
        let key = norm_cmp(&canon);
        self.inner.lock().unwrap().files.contains(&key)
    }

    pub fn is_approved_dir_or_ancestor(&self, path: &str) -> bool {
        let dirs = self.get_dirs();
        dirs.iter()
            .any(|d| is_within_root(path, &d.to_string_lossy(), false))
    }
}

fn collect_configured_library_roots(cfg: &ConfigManager) -> Vec<String> {
    let mut raw = Vec::new();
    for key in ["extract_path", "default_download_path"] {
        let val = cfg.get_str(key);
        let trimmed = val.trim();
        if !trimmed.is_empty() {
            raw.push(trimmed.to_string());
        }
    }
    raw.push(get_home_dir().join("Games").to_string_lossy().to_string());
    raw
}

/// Collects canonicalized non-dangerous game library roots from config and native dialogs.
pub fn get_allowed_library_roots(
    cfg: &ConfigManager,
    approved: Option<&ApprovedPathRegistry>,
) -> Vec<PathBuf> {
    let mut raw_roots = collect_configured_library_roots(cfg);
    if let Some(reg) = approved {
        for d in reg.get_dirs() {
            raw_roots.push(d.to_string_lossy().to_string());
        }
    }

    let mut roots = Vec::new();
    let mut seen = HashSet::new();
    for r in raw_roots {
        if is_dangerous_system_path(&r) || has_symlink_or_reparse(&r) {
            continue;
        }
        let Ok(canon) = canonicalize_path(&r) else {
            continue;
        };
        let key = norm_cmp(&canon);
        if seen.insert(key) {
            roots.push(canon);
        }
    }
    roots
}

/// Validates extraction destination against configured library roots,
/// native-dialog approved paths, or an existing valid game installation path.
pub fn validate_extract_dir(
    candidate: &str,
    cfg: &ConfigManager,
    approved: Option<&ApprovedPathRegistry>,
    existing_game_location: Option<&str>,
) -> Result<PathBuf, String> {
    if candidate.trim().is_empty() {
        return Err("Missing extract directory".to_string());
    }
    if is_dangerous_system_path(candidate) {
        return Err("Extraction into system, root, or protected user directory is forbidden".to_string());
    }
    if has_symlink_or_reparse(candidate) {
        return Err("Extraction into symlink or reparse point is forbidden".to_string());
    }

    let canon = canonicalize_path(candidate)?;
    let canon_str = canon.to_string_lossy().to_string();

    let roots = get_allowed_library_roots(cfg, approved);
    for root in &roots {
        if is_within_root(&canon_str, &root.to_string_lossy(), false) {
            return Ok(canon);
        }
    }

    if let Some(existing) = existing_game_location {
        let ex = existing.trim();
        if !ex.is_empty() && !is_dangerous_system_path(ex) && !has_symlink_or_reparse(ex) {
            if is_within_root(&canon_str, ex, false) {
                return Ok(canon);
            }
            if let Some(parent) = lexically_normalize(Path::new(ex)).parent() {
                if let Ok(existing_parent) = canonicalize_path(&parent.to_string_lossy()) {
                    let parent_str = existing_parent.to_string_lossy().to_string();
                    if roots
                        .iter()
                        .any(|r| is_within_root(&parent_str, &r.to_string_lossy(), false))
                        && norm_cmp(&canon) == norm_cmp(&existing_parent)
                    {
                        return Ok(canon);
                    }
                }
            }
        }
    }

    Err(format!(
        "Extraction path '{}' is outside allowed game library directories",
        candidate
    ))
}

/// Validates archive path against configured `download_path`, registered
/// downloader jobs, and native-dialog approved files/directories.
pub fn validate_archive_path(
    candidate: &str,
    cfg: &ConfigManager,
    registered_dest_files: &[String],
    approved: Option<&ApprovedPathRegistry>,
) -> Result<PathBuf, String> {
    if candidate.trim().is_empty() {
        return Err("Missing archive_path".to_string());
    }
    if has_raw_unc_or_device_prefix(candidate) || has_symlink_or_reparse(candidate) {
        return Err("Invalid or symlinked archive path".to_string());
    }

    let canon = canonicalize_path(candidate)?;
    let canon_str = canon.to_string_lossy().to_string();

    let mut dl_roots = Vec::new();
    let cfg_dl = cfg.get_str("download_path");
    if !cfg_dl.trim().is_empty() {
        dl_roots.push(cfg_dl.trim().to_string());
    }
    dl_roots.push(
        get_home_dir()
            .join("Downloads")
            .join("OFME")
            .to_string_lossy()
            .to_string(),
    );

    for r in dl_roots {
        if !is_dangerous_system_path(&r)
            && !has_symlink_or_reparse(&r)
            && is_within_root(&canon_str, &r, true)
        {
            return Ok(canon);
        }
    }

    let canon_key = norm_cmp(&canon);
    for dest in registered_dest_files {
        if !dest.trim().is_empty() {
            if let Ok(dc) = canonicalize_path(dest) {
                if norm_cmp(&dc) == canon_key {
                    return Ok(canon);
                }
            }
        }
    }

    if let Some(reg) = approved {
        if reg.is_approved_file(&canon_str) || reg.is_approved_dir_or_ancestor(&canon_str) {
            return Ok(canon);
        }
    }

    Err(format!(
        "Archive path '{}' is outside allowed download directories",
        candidate
    ))
}

/// Validates a game installation folder for mark-status, runner install, and removal.
/// Must be a proper subdirectory inside a configured library root (never a root
/// itself) or an explicitly approved directory, and never a dangerous system path or symlink.
pub fn validate_game_location(
    candidate: &str,
    cfg: &ConfigManager,
    approved: Option<&ApprovedPathRegistry>,
) -> Result<PathBuf, String> {
    if candidate.trim().is_empty() {
        return Err("Missing game location".to_string());
    }
    if is_dangerous_system_path(candidate) {
        return Err("Protected system or user root path cannot be used as a game folder".to_string());
    }
    if has_symlink_or_reparse(candidate) {
        return Err("Symlink or reparse point cannot be used as a game folder".to_string());
    }

    let canon = canonicalize_path(candidate)?;
    let canon_str = canon.to_string_lossy().to_string();

    if let Some(reg) = approved {
        if reg.is_approved_dir_or_ancestor(&canon_str) {
            return Ok(canon);
        }
    }

    for root in collect_configured_library_roots(cfg) {
        if !is_dangerous_system_path(&root)
            && !has_symlink_or_reparse(&root)
            && is_within_root(&canon_str, &root, true)
        {
            return Ok(canon);
        }
    }

    Err(format!(
        "Game location '{}' must reside inside a configured game library subfolder",
        candidate
    ))
}

/// Validates a game executable path before launching, runner selection, or Steam shortcut creation.
pub fn validate_game_exe(
    candidate: &str,
    game_location: &str,
    cfg: &ConfigManager,
    approved: Option<&ApprovedPathRegistry>,
) -> Result<PathBuf, String> {
    if candidate.trim().is_empty() {
        return Err("Missing executable path".to_string());
    }
    if is_dangerous_system_path(candidate) {
        return Err("Executable path points inside a protected system directory".to_string());
    }
    if has_symlink_or_reparse(candidate) {
        return Err("Executable path cannot traverse symlinks or reparse points".to_string());
    }

    let canon = canonicalize_path(candidate)?;
    let canon_str = canon.to_string_lossy().to_string();

    if !canon_str.to_ascii_lowercase().ends_with(".exe") {
        return Err("Target file must be a .exe executable".to_string());
    }
    if !canon.is_file() {
        return Err("Target executable does not exist".to_string());
    }

    if let Some(reg) = approved {
        if reg.is_approved_file(&canon_str) || reg.is_approved_dir_or_ancestor(&canon_str) {
            return Ok(canon);
        }
    }

    let gl = game_location.trim();
    if !gl.is_empty()
        && !is_dangerous_system_path(gl)
        && !has_symlink_or_reparse(gl)
        && is_within_root(&canon_str, gl, true)
    {
        return Ok(canon);
    }

    for root in collect_configured_library_roots(cfg) {
        if !is_dangerous_system_path(&root)
            && !has_symlink_or_reparse(&root)
            && is_within_root(&canon_str, &root, true)
        {
            return Ok(canon);
        }
    }

    Err("Executable path is outside allowed game installation directories".to_string())
}

/// Validates that a Steam launch URL is strictly `steam://rungameid/<digits>`.
pub fn validate_steam_rungame_url(url: &str) -> bool {
    let trimmed = url.trim();
    const PREFIX: &str = "steam://rungameid/";
    if trimmed.len() <= PREFIX.len() {
        return false;
    }
    let (head, tail) = trimmed.split_at(PREFIX.len());
    head.eq_ignore_ascii_case(PREFIX) && tail.bytes().all(|b| b.is_ascii_digit())
}

fn is_forbidden_ipv4(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    ip.is_loopback()
        || ip.is_private()
        || ip.is_link_local()
        || ip.is_multicast()
        || ip.is_broadcast()
        || ip.is_unspecified()
        || ip.is_documentation()
        || o[0] == 0
        || (o[0] == 100 && (o[1] & 0xC0) == 64) // 100.64.0.0/10 CGNAT
        || o[0] >= 240 // 240.0.0.0/4 reserved
}

fn is_forbidden_ipv6(ip: Ipv6Addr) -> bool {
    if let Some(v4) = ip.to_ipv4_mapped() {
        return is_forbidden_ipv4(v4);
    }
    let seg0 = ip.segments()[0];
    ip.is_loopback()
        || ip.is_unspecified()
        || ip.is_multicast()
        || (seg0 & 0xfe00) == 0xfc00 // fc00::/7 unique local
        || (seg0 & 0xffc0) == 0xfe80 // fe80::/10 link-local
}

fn is_forbidden_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(v4) => is_forbidden_ipv4(v4),
        IpAddr::V6(v6) => is_forbidden_ipv6(v6),
    }
}

/// Non-blocking navigation URL validator for WebView2 `on_navigation`.
/// Avoids synchronous DNS resolution on the UI thread while allowing
/// `about:blank`, `blob:`, `data:`, and non-local/non-private `http`/`https` URLs.
pub fn validate_navigation_url_fast(url: &str) -> bool {
    let raw = url.trim();
    if raw.is_empty() {
        return false;
    }
    let lower = raw.to_ascii_lowercase();
    if lower == "about:blank" || lower.starts_with("blob:") || lower.starts_with("data:") {
        return true;
    }
    let Ok(parsed) = reqwest::Url::parse(raw) else {
        return false;
    };
    let scheme = parsed.scheme().to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return false;
    }
    let Some(host_raw) = parsed.host_str() else {
        return false;
    };
    let host_unbracketed = host_raw
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']');
    if let Ok(ip) = host_unbracketed.parse::<IpAddr>() {
        return !is_forbidden_ip(ip);
    }
    let hostname = host_unbracketed.to_ascii_lowercase();
    let hostname = hostname.trim_end_matches('.');
    if hostname.is_empty()
        || hostname == "localhost"
        || hostname.ends_with(".localhost")
        || hostname.ends_with(".local")
        || hostname == "metadata.google.internal"
    {
        return false;
    }
    true
}

/// Validates download URLs against SSRF: requires `http`/`https` scheme and
/// blocks localhost, local domains, and loopback/private/link-local/reserved IPs.
pub fn validate_download_url(url: &str) -> Result<String, String> {
    let raw = url.trim();
    if raw.is_empty() {
        return Err("Missing URL".to_string());
    }
    let parsed = reqwest::Url::parse(raw).map_err(|_| "Malformed URL".to_string())?;

    let scheme = parsed.scheme().to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return Err(format!("Unsupported URL scheme '{}'", scheme));
    }

    let Some(host_raw) = parsed.host_str() else {
        return Err("URL missing hostname".to_string());
    };
    let host_unbracketed = host_raw
        .trim()
        .trim_start_matches('[')
        .trim_end_matches(']');

    if let Ok(ip) = host_unbracketed.parse::<IpAddr>() {
        if is_forbidden_ip(ip) {
            return Err(format!("Download URL target IP '{}' is forbidden", ip));
        }
        return Ok(raw.to_string());
    }

    let hostname = host_unbracketed.to_ascii_lowercase();
    let hostname = hostname.trim_end_matches('.');
    if hostname.is_empty() {
        return Err("URL missing hostname".to_string());
    }
    if hostname == "localhost"
        || hostname.ends_with(".localhost")
        || hostname.ends_with(".local")
        || hostname == "metadata.google.internal"
    {
        return Err(format!("URL hostname '{}' is not allowed", hostname));
    }

    let port = parsed.port_or_known_default().unwrap_or(80);
    if let Ok(addrs) = (hostname, port).to_socket_addrs() {
        for addr in addrs {
            if is_forbidden_ip(addr.ip()) {
                return Err(format!(
                    "Download URL resolves to forbidden address '{}'",
                    addr.ip()
                ));
            }
        }
    }

    Ok(raw.to_string())
}

/// Filters download metadata JSON object to the allowlisted keys.
pub fn sanitize_download_meta(raw: &Map<String, Value>) -> Map<String, Value> {
    let mut out = Map::new();
    for &key in ALLOWED_DOWNLOAD_META_KEYS {
        if let Some(val) = raw.get(key) {
            out.insert(key.to_string(), val.clone());
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let dir = std::env::temp_dir().join(format!(
            "fanta_sec_test_{}_{}_{}",
            label,
            std::process::id(),
            nanos
        ));
        let _ = fs::create_dir_all(&dir);
        dir
    }

    fn make_test_config(lib_root: &Path, dl_root: &Path) -> ConfigManager {
        let mut cfg = ConfigManager::default();
        cfg.settings.insert(
            "extract_path".into(),
            json!(lib_root.to_string_lossy().to_string()),
        );
        cfg.settings.insert(
            "default_download_path".into(),
            json!(lib_root.to_string_lossy().to_string()),
        );
        cfg.settings.insert(
            "download_path".into(),
            json!(dl_root.to_string_lossy().to_string()),
        );
        cfg
    }

    #[test]
    fn test_generate_api_token_format_and_uniqueness() {
        let t1 = generate_api_token();
        let t2 = generate_api_token();
        assert_eq!(t1.len(), 64);
        assert_eq!(t2.len(), 64);
        assert!(t1.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()));
        assert_ne!(t1, t2);
    }

    #[test]
    fn test_unc_and_device_prefix_rejection() {
        assert!(has_raw_unc_or_device_prefix(""));
        assert!(has_raw_unc_or_device_prefix("   "));
        assert!(has_raw_unc_or_device_prefix("foo\0bar"));
        assert!(has_raw_unc_or_device_prefix(r"\\server\share\file.zip"));
        assert!(has_raw_unc_or_device_prefix("//server/share/file.zip"));
        assert!(has_raw_unc_or_device_prefix(r"\\?\C:\Windows\System32"));
        assert!(!has_raw_unc_or_device_prefix(r"C:\Games\MyGame"));
    }

    #[test]
    fn test_is_within_root_boundary() {
        let base = make_temp_dir("boundary");
        let games = base.join("Games");
        let games2 = base.join("Games2");
        let sub = games.join("Peak");
        fs::create_dir_all(&sub).unwrap();
        fs::create_dir_all(&games2).unwrap();

        let g = games.to_string_lossy();
        let g2 = games2.to_string_lossy();
        let s = sub.to_string_lossy();

        assert!(is_within_root(&g, &g, false));
        assert!(!is_within_root(&g, &g, true));
        assert!(is_within_root(&s, &g, true));
        assert!(!is_within_root(&g2, &g, false));
        assert!(!is_within_root(&g2, &g, true));

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn test_dangerous_system_paths() {
        #[cfg(target_os = "windows")]
        {
            assert!(is_dangerous_system_path(r"C:\"));
            assert!(is_dangerous_system_path(r"C:\Windows"));
            assert!(is_dangerous_system_path(r"C:\Windows\System32"));
            assert!(is_dangerous_system_path(r"C:\Program Files"));
            assert!(is_dangerous_system_path(r"C:\Program Files\WinRAR"));
            assert!(is_dangerous_system_path(r"C:\Users"));
            let home = get_home_dir();
            assert!(is_dangerous_system_path(&home.to_string_lossy()));
            assert!(is_dangerous_system_path(&home.join("Desktop").to_string_lossy()));
            assert!(is_dangerous_system_path(&home.join("Documents").to_string_lossy()));
            assert!(is_dangerous_system_path(&home.join("Downloads").to_string_lossy()));
            // Proper subdir under Downloads should be allowed
            assert!(!is_dangerous_system_path(
                &home.join("Downloads").join("OFME").to_string_lossy()
            ));
            // Startup folder must be blocked recursively
            assert!(is_dangerous_system_path(
                &home
                    .join("AppData")
                    .join("Roaming")
                    .join("Microsoft")
                    .join("Windows")
                    .join("Start Menu")
                    .join("Programs")
                    .join("Startup")
                    .join("evil.bat")
                    .to_string_lossy()
            ));
        }
        assert!(is_dangerous_system_path(r"\\server\share"));
    }

    #[test]
    fn test_validate_steam_rungame_url() {
        assert!(validate_steam_rungame_url("steam://rungameid/123456"));
        assert!(validate_steam_rungame_url("STEAM://RUNGAMEID/480"));
        assert!(!validate_steam_rungame_url("steam://rungameid/"));
        assert!(!validate_steam_rungame_url("steam://rungameid/123&calc"));
        assert!(!validate_steam_rungame_url("steam://install/480"));
        assert!(!validate_steam_rungame_url("https://example.com"));
    }

    #[test]
    fn test_validate_download_url_ssrf() {
        assert!(validate_download_url("http://127.0.0.1:5004/api/status").is_err());
        assert!(validate_download_url("http://localhost:8080/file.zip").is_err());
        assert!(validate_download_url("http://sub.localhost/file.zip").is_err());
        assert!(validate_download_url("http://printer.local/file.zip").is_err());
        assert!(validate_download_url("http://metadata.google.internal/").is_err());
        assert!(validate_download_url("http://169.254.169.254/latest/meta-data/").is_err());
        assert!(validate_download_url("http://10.0.0.5/archive.rar").is_err());
        assert!(validate_download_url("http://192.168.1.10/archive.rar").is_err());
        assert!(validate_download_url("http://172.16.0.1/archive.rar").is_err());
        assert!(validate_download_url("http://100.64.0.1/archive.rar").is_err());
        assert!(validate_download_url("http://[::1]/archive.rar").is_err());
        assert!(validate_download_url("http://[::ffff:127.0.0.1]/archive.rar").is_err());
        assert!(validate_download_url("file:///C:/Windows/win.ini").is_err());
        assert!(validate_download_url("ftp://example.com/game.zip").is_err());
        assert!(validate_download_url("https://93.184.216.34/game.zip").is_ok());
    }

    #[test]
    fn test_validate_navigation_url_fast() {
        assert!(validate_navigation_url_fast("about:blank"));
        assert!(validate_navigation_url_fast("blob:https://bzzhr.to/1234"));
        assert!(validate_navigation_url_fast("data:text/html,ok"));
        assert!(validate_navigation_url_fast("https://challenges.cloudflare.com/turnstile"));
        assert!(validate_navigation_url_fast("https://bzzhr.to/fkxb3ieql6v2"));
        assert!(!validate_navigation_url_fast("file:///C:/Windows/win.ini"));
        assert!(!validate_navigation_url_fast("javascript:alert(1)"));
        assert!(!validate_navigation_url_fast("http://127.0.0.1:5004/api/status"));
        assert!(!validate_navigation_url_fast("http://localhost:1430/"));
        assert!(!validate_navigation_url_fast("http://192.168.1.1/"));
        assert!(!validate_navigation_url_fast("http://[::1]/"));
    }

    #[test]
    fn test_validate_extract_archive_location_exe_and_approved() {
        let base = make_temp_dir("paths");
        let lib = base.join("Games");
        let dl = base.join("Downloads");
        let outside = base.join("Outside");
        let game_dir = lib.join("CoolGame");
        let game_exe = game_dir.join("CoolGame.exe");
        let outside_exe = outside.join("App.exe");
        let archive_in_dl = dl.join("CoolGame.zip");
        let archive_outside = outside.join("Other.zip");
        fs::create_dir_all(&game_dir).unwrap();
        fs::create_dir_all(&dl).unwrap();
        fs::create_dir_all(&outside).unwrap();
        fs::write(&game_exe, b"mz").unwrap();
        fs::write(&outside_exe, b"mz").unwrap();
        fs::write(&archive_in_dl, b"pk").unwrap();
        fs::write(&archive_outside, b"pk").unwrap();

        let cfg = make_test_config(&lib, &dl);
        let reg = ApprovedPathRegistry::default();

        // extract_dir
        assert!(validate_extract_dir(&lib.to_string_lossy(), &cfg, Some(&reg), None).is_ok());
        assert!(validate_extract_dir(&lib.join("NewGame").to_string_lossy(), &cfg, Some(&reg), None).is_ok());
        assert!(validate_extract_dir(&outside.to_string_lossy(), &cfg, Some(&reg), None).is_err());

        // archive_path
        assert!(validate_archive_path(&archive_in_dl.to_string_lossy(), &cfg, &[], Some(&reg)).is_ok());
        assert!(validate_archive_path(&dl.to_string_lossy(), &cfg, &[], Some(&reg)).is_err());
        assert!(validate_archive_path(&archive_outside.to_string_lossy(), &cfg, &[], Some(&reg)).is_err());
        assert!(validate_archive_path(
            &archive_outside.to_string_lossy(),
            &cfg,
            &[archive_outside.to_string_lossy().to_string()],
            Some(&reg)
        )
        .is_ok());

        // game_location
        assert!(validate_game_location(&game_dir.to_string_lossy(), &cfg, Some(&reg)).is_ok());
        assert!(validate_game_location(&lib.to_string_lossy(), &cfg, Some(&reg)).is_err());
        assert!(validate_game_location(&outside.to_string_lossy(), &cfg, Some(&reg)).is_err());

        // game_exe
        assert!(validate_game_exe(&game_exe.to_string_lossy(), &game_dir.to_string_lossy(), &cfg, Some(&reg)).is_ok());
        assert!(validate_game_exe(&outside_exe.to_string_lossy(), "", &cfg, Some(&reg)).is_err());
        assert!(validate_game_exe(&archive_in_dl.to_string_lossy(), &dl.to_string_lossy(), &cfg, Some(&reg)).is_err());

        // Approval unlocks outside paths
        assert!(reg.add(&outside_exe.to_string_lossy(), "file").is_ok());
        assert!(validate_game_exe(&outside_exe.to_string_lossy(), "", &cfg, Some(&reg)).is_ok());
        assert!(reg.add(&outside.to_string_lossy(), "dir").is_ok());
        assert!(validate_extract_dir(&outside.to_string_lossy(), &cfg, Some(&reg), None).is_ok());
        assert!(validate_archive_path(&archive_outside.to_string_lossy(), &cfg, &[], Some(&reg)).is_ok());

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn test_sanitize_download_meta() {
        let mut raw = Map::new();
        raw.insert("title".into(), json!("Peak"));
        raw.insert("extract_dir".into(), json!(r"D:\Games"));
        raw.insert("custom_location".into(), json!(r"C:\Windows"));
        raw.insert("location".into(), json!(r"C:\Windows"));
        raw.insert("archive_password".into(), json!("secret"));
        let clean = sanitize_download_meta(&raw);
        assert!(clean.contains_key("title"));
        assert!(clean.contains_key("extract_dir"));
        assert!(!clean.contains_key("custom_location"));
        assert!(!clean.contains_key("location"));
        assert!(!clean.contains_key("archive_password"));
    }
}
