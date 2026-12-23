"""
Fanta OFME Downloader - Security & Access Control Module
Provides per-session API authentication, Host/Origin/CORS enforcement,
OAuth single-use nonces, native-dialog path approval, canonical path
validation, and SSRF URL filtering.
"""

import hmac
import ipaddress
import os
import re
import secrets
import socket
import stat
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

from flask import Response, g, jsonify, request


ALLOWED_LOCAL_HOSTS: Set[str] = {"127.0.0.1", "localhost", "::1", "[::1]"}
ALLOWED_TAURI_ORIGINS: Set[str] = {
    "http://tauri.localhost",
    "https://tauri.localhost",
    "tauri://localhost",
}
ALLOWED_SOCKET_ORIGINS: List[str] = [
    "file://",
    "http://tauri.localhost",
    "https://tauri.localhost",
    "tauri://localhost",
]
if os.environ.get("FANTA_SOURCE_MODE") == "1":
    ALLOWED_SOCKET_ORIGINS.extend([
        "http://127.0.0.1:1430",
        "http://localhost:1430",
    ])

OAUTH_PUBLIC_EXEMPT_PATHS: Set[str] = {
    "/api/cloud/login",
    "/api/cloud/save-token",
    "/api/cloud/oauth_callback",
}
OAUTH_SAME_ORIGIN_PATHS: Set[str] = {
    "/api/cloud/login",
    "/api/cloud/save-token",
}

_STEAM_RUNGAME_RE = re.compile(r"^steam://rungameid/\d+$", re.IGNORECASE)
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)


def init_api_token() -> str:
    """
    Initializes the per-session API authentication token.
    Reads from stdin pipe when launched with FANTA_REQUIRE_AUTH=1,
    falls back to FANTA_API_TOKEN env var if set, or generates a fresh
    cryptographically random 256-bit hex token.
    """
    if os.environ.get("FANTA_REQUIRE_AUTH") == "1":
        try:
            if sys.stdin is not None and not sys.stdin.isatty():
                line = sys.stdin.readline().strip()
                if line.startswith("FANTA_API_TOKEN="):
                    token = line[len("FANTA_API_TOKEN="):].strip()
                    if token:
                        return token
        except Exception:
            pass

    env_token = (os.environ.get("FANTA_API_TOKEN") or "").strip()
    if env_token:
        return env_token

    return secrets.token_hex(32)


def verify_api_token(provided: Optional[str], expected: str) -> bool:
    """Constant-time verification of a Bearer or raw API token."""
    if not provided or not expected or not isinstance(provided, str):
        return False
    token = provided.strip()
    if token[:7].lower() == "bearer ":
        token = token[7:].strip()
    if not token:
        return False
    return hmac.compare_digest(token, expected)


class OAuthNonceStore:
    """Thread-safe store for short-lived single-use Google OAuth nonces."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._nonces: Dict[str, float] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, exp in self._nonces.items() if exp <= now]
        for k in expired:
            self._nonces.pop(k, None)

    def issue(self, ttl_seconds: int = 600) -> str:
        now = time.time()
        nonce = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_locked(now)
            self._nonces[nonce] = now + max(1, int(ttl_seconds))
        return nonce

    def verify(self, nonce: Optional[str], consume: bool = False) -> bool:
        if not nonce or not isinstance(nonce, str):
            return False
        key = nonce.strip()
        if not key:
            return False
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            exp = self._nonces.get(key)
            if exp is None or exp <= now:
                return False
            if consume:
                self._nonces.pop(key, None)
            return True

    def consume(self, nonce: Optional[str]) -> bool:
        return self.verify(nonce, consume=True)


def _has_raw_unc_or_device_prefix(path: str) -> bool:
    """Rejects NUL bytes, UNC network paths, and Windows device namespaces."""
    if not path or not isinstance(path, str):
        return True
    if "\x00" in path:
        return True
    raw = path.strip()
    if not raw:
        return True
    norm_slashes = raw.replace("/", "\\")
    if norm_slashes.startswith("\\\\"):
        return True
    return False


def has_symlink_or_reparse(path: str) -> bool:
    """
    Returns True if path or any existing ancestor is a symlink or Windows
    reparse point (e.g. NTFS junction).
    """
    if _has_raw_unc_or_device_prefix(path):
        return True

    cur = os.path.abspath(os.path.normpath(path.strip()))
    while cur:
        try:
            if os.path.lexists(cur):
                if os.path.islink(cur):
                    return True
                if os.name == "nt":
                    st = os.lstat(cur)
                    attrs = getattr(st, "st_file_attributes", 0)
                    if attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
                        return True
        except OSError:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return False


def canonicalize_path(path: str) -> str:
    """Validates syntax and resolves canonical realpath without symlinks/traversal."""
    if _has_raw_unc_or_device_prefix(path):
        raise ValueError("Invalid or unsupported path prefix")
    cleaned = os.path.abspath(os.path.normpath(path.strip()))
    real = os.path.realpath(cleaned)
    if _has_raw_unc_or_device_prefix(real):
        raise ValueError("Resolved path uses unsupported UNC or device prefix")
    return real


def _norm_cmp(path: str) -> str:
    return os.path.normcase(os.path.normpath(path)).rstrip("\\/")


def is_within_root(target: str, root: str, require_subdir: bool = False) -> bool:
    """
    Checks whether canonical target resides inside canonical root using
    os.path.commonpath. When require_subdir=True, exact equality fails.
    """
    try:
        t_canon = canonicalize_path(target)
        r_canon = canonicalize_path(root)
    except ValueError:
        return False

    t_cmp = os.path.normcase(t_canon)
    r_cmp = os.path.normcase(r_canon)
    try:
        common = os.path.commonpath([t_cmp, r_cmp])
    except ValueError:
        return False

    if common != r_cmp:
        return False
    if require_subdir and t_cmp == r_cmp:
        return False
    return True


def is_dangerous_system_path(path: str) -> bool:
    """
    Returns True for drive roots, Windows/Program system folders, user profile root,
    top-level Desktop/Documents/Downloads/AppData exact folders, and Startup folders.
    """
    if _has_raw_unc_or_device_prefix(path):
        return True
    try:
        canon = canonicalize_path(path)
    except ValueError:
        return True

    norm = _norm_cmp(canon)
    if not norm:
        return True

    # Reject drive roots (e.g. C:, C:\, /)
    drive, tail = os.path.splitdrive(canon)
    if len(canon.rstrip("\\/")) <= 3 or tail in ("", "\\", "/") or os.path.dirname(canon) == canon:
        return True

    # Recursive blocks: system directories and anything beneath them
    recursive_blocked: List[str] = []
    if os.name == "nt":
        sys_drive = (os.environ.get("SystemDrive") or drive or "C:").rstrip("\\/")
        win_dir = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or f"{sys_drive}\\Windows"
        pf_dir = os.environ.get("ProgramFiles") or f"{sys_drive}\\Program Files"
        pf86_dir = os.environ.get("ProgramFiles(x86)") or f"{sys_drive}\\Program Files (x86)"
        pd_dir = os.environ.get("ProgramData") or f"{sys_drive}\\ProgramData"
        recursive_blocked.extend([win_dir, pf_dir, pf86_dir, pd_dir])

        # Also block Startup directories for current and all users
        appdata = os.environ.get("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")
        recursive_blocked.append(os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"))
        recursive_blocked.append(os.path.join(pd_dir, "Microsoft", "Windows", "Start Menu", "Programs", "Startup"))
    else:
        recursive_blocked.extend(["/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/root", "/sbin", "/sys", "/usr"])

    for root in recursive_blocked:
        if root:
            try:
                if is_within_root(canon, root, require_subdir=False):
                    return True
            except Exception:
                pass

    # Fallback check for Start Menu\Programs\Startup on any drive/profile
    norm_fwd = norm.replace("\\", "/")
    if "/start menu/programs/startup" in norm_fwd:
        return True

    # Exact blocks: user profile root and sensitive top-level user directories
    home = os.path.expanduser("~")
    exact_blocked: Set[str] = {_norm_cmp(home)}
    if os.name == "nt":
        sys_drive = (os.environ.get("SystemDrive") or "C:").rstrip("\\/")
        exact_blocked.add(_norm_cmp(f"{sys_drive}\\Users"))
        for sub in (
            "Desktop",
            "Documents",
            "Downloads",
            "AppData",
            os.path.join("AppData", "Roaming"),
            os.path.join("AppData", "Local"),
        ):
            exact_blocked.add(_norm_cmp(os.path.join(home, sub)))

    if norm in exact_blocked:
        return True

    return False


class ApprovedPathRegistry:
    """Tracks canonical directories and files approved via native OS file dialogs."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._dirs: Set[str] = set()
        self._files: Set[str] = set()

    def add(self, path: str, kind: str = "dir") -> Tuple[bool, str]:
        if not path or not isinstance(path, str):
            return False, "Missing path"
        if is_dangerous_system_path(path):
            return False, "Cannot approve protected system or user root directory"
        if has_symlink_or_reparse(path):
            return False, "Cannot approve symlink or reparse-point path"

        try:
            canon = canonicalize_path(path)
        except ValueError as e:
            return False, str(e)

        k = (kind or "dir").strip().lower()
        with self._lock:
            if k == "file":
                self._files.add(os.path.normcase(canon))
            else:
                self._dirs.add(canon)
        return True, canon

    def get_dirs(self) -> List[str]:
        with self._lock:
            return list(self._dirs)

    def is_approved_file(self, path: str) -> bool:
        try:
            canon = os.path.normcase(canonicalize_path(path))
        except ValueError:
            return False
        with self._lock:
            return canon in self._files

    def is_approved_dir_or_ancestor(self, path: str) -> bool:
        with self._lock:
            dirs = list(self._dirs)
        for d in dirs:
            if is_within_root(path, d, require_subdir=False):
                return True
        return False


def get_allowed_library_roots(config: Any, approved_registry: Optional[ApprovedPathRegistry] = None) -> List[str]:
    """Collects canonicalized non-dangerous game library roots from config and native dialogs."""
    raw_roots: List[str] = []
    if config is not None and hasattr(config, "get"):
        for key in ("extract_path", "default_download_path"):
            val = config.get(key)
            if val and isinstance(val, str) and val.strip():
                raw_roots.append(val.strip())

    raw_roots.append(os.path.join(os.path.expanduser("~"), "Games"))

    if approved_registry is not None:
        raw_roots.extend(approved_registry.get_dirs())

    roots: List[str] = []
    seen: Set[str] = set()
    for r in raw_roots:
        if is_dangerous_system_path(r) or has_symlink_or_reparse(r):
            continue
        try:
            canon = canonicalize_path(r)
        except ValueError:
            continue
        cmp_key = os.path.normcase(canon)
        if cmp_key not in seen:
            seen.add(cmp_key)
            roots.append(canon)
    return roots


def validate_extract_dir(
    candidate: str,
    config: Any,
    approved_registry: Optional[ApprovedPathRegistry] = None,
    existing_game_location: Optional[str] = None,
) -> Tuple[bool, str]:
    """
    Validates extraction destination against configured library roots,
    native-dialog approved paths, or an existing valid game installation path.
    """
    if not candidate or not isinstance(candidate, str):
        return False, "Missing extract directory"
    if is_dangerous_system_path(candidate):
        return False, "Extraction into system, root, or protected user directory is forbidden"
    if has_symlink_or_reparse(candidate):
        return False, "Extraction into symlink or reparse point is forbidden"

    try:
        canon = canonicalize_path(candidate)
    except ValueError as e:
        return False, str(e)

    roots = get_allowed_library_roots(config, approved_registry)
    for root in roots:
        if is_within_root(canon, root, require_subdir=False):
            return True, canon

    if existing_game_location and not is_dangerous_system_path(existing_game_location) and not has_symlink_or_reparse(existing_game_location):
        if is_within_root(canon, existing_game_location, require_subdir=False):
            return True, canon
        try:
            existing_parent = canonicalize_path(os.path.dirname(os.path.normpath(existing_game_location)))
            if any(is_within_root(existing_parent, r, require_subdir=False) for r in roots):
                if os.path.normcase(canon) == os.path.normcase(existing_parent):
                    return True, canon
        except ValueError:
            pass

    return False, f"Extraction path '{candidate}' is outside allowed game library directories"


def validate_archive_path(
    candidate: str,
    config: Any,
    downloader: Any = None,
    approved_registry: Optional[ApprovedPathRegistry] = None,
) -> Tuple[bool, str]:
    """
    Validates archive path for /api/extract against configured download_path,
    registered downloader jobs, and native-dialog approved files/directories.
    """
    if not candidate or not isinstance(candidate, str):
        return False, "Missing archive_path"
    if _has_raw_unc_or_device_prefix(candidate) or has_symlink_or_reparse(candidate):
        return False, "Invalid or symlinked archive path"

    try:
        canon = canonicalize_path(candidate)
    except ValueError as e:
        return False, str(e)

    dl_roots: List[str] = []
    if config is not None and hasattr(config, "get"):
        dl_cfg = config.get("download_path")
        if dl_cfg and isinstance(dl_cfg, str) and dl_cfg.strip():
            dl_roots.append(dl_cfg.strip())
    if downloader is not None:
        dl_attr = getattr(downloader, "download_path", None)
        if dl_attr and isinstance(dl_attr, str) and dl_attr.strip():
            dl_roots.append(dl_attr.strip())
    dl_roots.append(os.path.join(os.path.expanduser("~"), "Downloads", "OFME"))

    for r in dl_roots:
        if not is_dangerous_system_path(r) and not has_symlink_or_reparse(r):
            if is_within_root(canon, r, require_subdir=True):
                return True, canon

    if downloader is not None and hasattr(downloader, "jobs") and isinstance(downloader.jobs, dict):
        canon_cmp = os.path.normcase(canon)
        for job in list(downloader.jobs.values()):
            dest = getattr(job, "dest_file", None)
            if dest:
                try:
                    if os.path.normcase(canonicalize_path(dest)) == canon_cmp:
                        return True, canon
                except ValueError:
                    continue

    if approved_registry is not None:
        if approved_registry.is_approved_file(canon) or approved_registry.is_approved_dir_or_ancestor(canon):
            return True, canon

    return False, f"Archive path '{candidate}' is outside allowed download directories"


def validate_game_location(
    candidate: str,
    config: Any,
    approved_registry: Optional[ApprovedPathRegistry] = None,
) -> Tuple[bool, str]:
    """
    Validates a game installation folder for mark-status, runner install, and removal.
    Must be a proper subdirectory inside an allowed library root (never a root itself)
    or an explicitly approved directory, and never a dangerous system path or symlink.
    """
    if not candidate or not isinstance(candidate, str):
        return False, "Missing game location"
    if is_dangerous_system_path(candidate):
        return False, "Protected system or user root path cannot be used as a game folder"
    if has_symlink_or_reparse(candidate):
        return False, "Symlink or reparse point cannot be used as a game folder"

    try:
        canon = canonicalize_path(candidate)
    except ValueError as e:
        return False, str(e)

    if approved_registry is not None and approved_registry.is_approved_dir_or_ancestor(canon):
        return True, canon

    # Check non-approved library roots with strict require_subdir=True so deleting a root itself is impossible
    lib_roots: List[str] = []
    if config is not None and hasattr(config, "get"):
        for key in ("extract_path", "default_download_path"):
            val = config.get(key)
            if val and isinstance(val, str) and val.strip():
                lib_roots.append(val.strip())
    lib_roots.append(os.path.join(os.path.expanduser("~"), "Games"))

    for root in lib_roots:
        if not is_dangerous_system_path(root) and not has_symlink_or_reparse(root):
            if is_within_root(canon, root, require_subdir=True):
                return True, canon

    return False, f"Game location '{candidate}' must reside inside a configured game library subfolder"


def validate_game_exe(
    candidate: str,
    game_location: str,
    config: Any,
    approved_registry: Optional[ApprovedPathRegistry] = None,
) -> Tuple[bool, str]:
    """
    Validates a game executable path before launching, runner selection, or Steam shortcut creation.
    """
    if not candidate or not isinstance(candidate, str):
        return False, "Missing executable path"
    if is_dangerous_system_path(candidate):
        return False, "Executable path points inside a protected system directory"
    if has_symlink_or_reparse(candidate):
        return False, "Executable path cannot traverse symlinks or reparse points"

    try:
        canon = canonicalize_path(candidate)
    except ValueError as e:
        return False, str(e)

    if not canon.lower().endswith(".exe"):
        return False, "Target file must be a .exe executable"
    if not os.path.isfile(canon):
        return False, "Target executable does not exist"

    # 1. Explicitly approved via native file/folder dialog
    if approved_registry is not None:
        if approved_registry.is_approved_file(canon) or approved_registry.is_approved_dir_or_ancestor(canon):
            return True, canon

    # 2. Inside validated server-side game_location
    if game_location and not is_dangerous_system_path(game_location) and not has_symlink_or_reparse(game_location):
        if is_within_root(canon, game_location, require_subdir=True):
            return True, canon

    # 3. Inside configured game library roots (proper subdir)
    lib_roots: List[str] = []
    if config is not None and hasattr(config, "get"):
        for key in ("extract_path", "default_download_path"):
            val = config.get(key)
            if val and isinstance(val, str) and val.strip():
                lib_roots.append(val.strip())
    lib_roots.append(os.path.join(os.path.expanduser("~"), "Games"))

    for root in lib_roots:
        if not is_dangerous_system_path(root) and not has_symlink_or_reparse(root):
            if is_within_root(canon, root, require_subdir=True):
                return True, canon

    return False, "Executable path is outside allowed game installation directories"


def validate_steam_rungame_url(url: str) -> bool:
    """Validates that a Steam launch URL is strictly steam://rungameid/<digits>."""
    if not url or not isinstance(url, str):
        return False
    return bool(_STEAM_RUNGAME_RE.match(url.strip()))


def _is_forbidden_ip(ip_obj: Any) -> bool:
    return bool(
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def validate_download_url(url: str) -> Tuple[bool, str]:
    """
    Validates download URLs against SSRF: requires http/https scheme and
    blocks localhost, local domains, and loopback/private/link-local IPs.
    """
    if not url or not isinstance(url, str):
        return False, "Missing URL"
    raw = url.strip()
    try:
        parsed = urlparse(raw)
    except Exception:
        return False, "Malformed URL"

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False, f"Unsupported URL scheme '{scheme}'"

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        return False, "URL missing hostname"

    if (
        hostname == "localhost"
        or hostname.endswith(".localhost")
        or hostname.endswith(".local")
        or hostname == "metadata.google.internal"
    ):
        return False, f"URL hostname '{hostname}' is not allowed"

    # Reject forbidden IP literals immediately
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if _is_forbidden_ip(ip_obj):
            return False, f"Download URL target IP '{hostname}' is forbidden"
        return True, raw
    except ValueError:
        pass

    # Resolve DNS if possible to block domains pointing to loopback/private/link-local ranges
    try:
        infos = socket.getaddrinfo(hostname, None)
        for info in infos:
            addr_str = info[4][0].split("%")[0]
            try:
                resolved_ip = ipaddress.ip_address(addr_str)
                if _is_forbidden_ip(resolved_ip):
                    return False, f"Download URL resolves to forbidden address '{addr_str}'"
            except ValueError:
                continue
    except socket.gaierror:
        # Offline/mocked unit-test domains like example.com cannot resolve without network;
        # localhost/.local/IP literals were already rejected above.
        pass
    except Exception:
        pass

    return True, raw


def _extract_host_without_port(host_header: Optional[str]) -> str:
    if not host_header:
        return ""
    h = host_header.strip().lower()
    if h.startswith("["):
        end_idx = h.find("]")
        if end_idx != -1:
            return h[: end_idx + 1]
    return h.split(":")[0]


def _is_same_local_origin(origin_norm: str, host_header: str) -> bool:
    try:
        p = urlparse(origin_norm)
    except Exception:
        return False
    if p.scheme != "http" or not p.hostname:
        return False
    origin_host = p.hostname.lower()
    if origin_host not in ("127.0.0.1", "localhost"):
        return False
    req_host = (host_header or "").strip().lower()
    if not req_host:
        return False
    return p.netloc.lower() == req_host


def register_security_middleware(
    app: Any,
    socketio: Any,
    api_token: str,
    oauth_nonces: Optional[OAuthNonceStore] = None,
) -> None:
    """
    Attaches Host validation, strict Origin/CORS blocking (no wildcard *),
    per-session API Bearer token auth, and Socket.IO handshake verification.
    """
    app.config["FANTA_API_TOKEN"] = api_token
    if oauth_nonces is not None:
        app.config["FANTA_OAUTH_NONCES"] = oauth_nonces

    allowed_socket_origins = {o.lower() for o in ALLOWED_SOCKET_ORIGINS}

    @app.before_request
    def _enforce_local_security():
        g.fanta_allowed_origin = None

        # 1. Host header validation (DNS rebinding protection)
        hostname = _extract_host_without_port(request.headers.get("Host") or request.host)
        if hostname not in ALLOWED_LOCAL_HOSTS:
            return jsonify({"success": False, "error": "Forbidden host"}), 403

        # 2. Strict Origin validation (never allow wildcard * or arbitrary web origins)
        origin = request.headers.get("Origin")
        if origin is not None:
            origin_norm = origin.strip().lower()
            origin_allowed = False

            if request.path.startswith("/socket.io"):
                if origin_norm in allowed_socket_origins:
                    origin_allowed = True
            elif request.path in OAUTH_SAME_ORIGIN_PATHS:
                if _is_same_local_origin(origin_norm, request.headers.get("Host") or request.host):
                    origin_allowed = True

            if not origin_allowed:
                return jsonify({"success": False, "error": "Origin not allowed"}), 403

            g.fanta_allowed_origin = origin.strip()
            if request.method == "OPTIONS":
                return Response(status=204)
        elif request.method == "OPTIONS":
            return Response(status=204)

        # 3. Bearer / X-Fanta-Token authentication on all /api/* routes (except OAuth popup routes)
        if request.path == "/api" or request.path.startswith("/api/"):
            if request.path not in OAUTH_PUBLIC_EXEMPT_PATHS:
                provided = request.headers.get("Authorization") or request.headers.get("X-Fanta-Token")
                if not verify_api_token(provided, api_token):
                    return jsonify({"success": False, "error": "Unauthorized"}), 401

        return None

    @app.after_request
    def _set_security_headers(response: Response) -> Response:
        # Remove any existing permissive CORS headers and only reflect exact allowlisted origin
        response.headers.pop("Access-Control-Allow-Origin", None)
        allowed_origin = getattr(g, "fanta_allowed_origin", None)
        if allowed_origin:
            response.headers["Access-Control-Allow-Origin"] = allowed_origin
            response.headers["Access-Control-Allow-Headers"] = "Content-Type,Authorization,X-Fanta-Token,X-OAuth-Nonce"
            response.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
            response.headers["Vary"] = "Origin"

        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    if socketio is not None:

        @socketio.on("connect")
        def _verify_socket_connect(auth=None):
            token = None
            if isinstance(auth, dict):
                token = auth.get("token")
            if not token:
                token = request.headers.get("Authorization") or request.headers.get("X-Fanta-Token")
            if not verify_api_token(token, api_token):
                return False
            return True
