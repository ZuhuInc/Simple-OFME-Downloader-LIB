"""
Fanta OFME Downloader - Core Download Manager & Worker Queue
Handles multi-threaded file downloads, resume support, dynamic stream resolution, automated archive extraction,
and real-time event broadcasting.
"""

import os
import re
import time
import shutil
import threading
import requests
from typing import Callable, Optional, Dict, Any, List

try:
    from .security import validate_download_url, validate_extract_dir
except ImportError:
    from backend.security import validate_download_url, validate_extract_dir


def sanitize_filename(filename: str) -> str:
    """Sanitizes filename for Windows filesystems, preventing illegal characters and NTFS alternate data streams."""
    if not filename:
        return "download.bin"
    # Replace colon with ' -' to preserve readable game titles (e.g. 'Zelda: Ocarina of Time' -> 'Zelda - Ocarina of Time')
    clean = re.sub(r'[:]+', ' -', filename)
    # Remove illegal Windows characters < > " / \ | ? *
    clean = re.sub(r'[<>"/\\|?*]', '_', clean)
    # Collapse multiple spaces and trim invalid trailing dots/spaces
    clean = re.sub(r'\s+', ' ', clean)
    clean = clean.strip('. ')
    return clean or "download.bin"


class DownloadJob:
    def __init__(self, job_id: str, url: str, dest_file: str, filename: str, meta: Dict[str, Any] = None):
        self.id = job_id
        self.url = url
        self.dest_file = dest_file
        self.filename = filename
        self.meta = meta or {}
        self.status = "queued"  # queued, resolving, connecting, downloading, extracting, paused, cancelled, completed, error
        self.total_bytes = 0
        self.downloaded_bytes = 0
        self.speed_bytes = 0
        self.progress = 0.0
        self.eta = ""
        self.error_msg = ""
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._cancel_flag = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "url": self.url,
            "filename": self.filename,
            "dest_file": self.dest_file,
            "meta": self.meta,
            "status": self.status,
            "total_bytes": self.total_bytes,
            "downloaded_bytes": self.downloaded_bytes,
            "speed_bytes": self.speed_bytes,
            "progress": self.progress,
            "eta": self.eta,
            "error_msg": self.error_msg
        }


class Downloader:
    def __init__(
        self,
        download_path: Optional[str] = None,
        max_concurrency: int = 2,
        config: Optional[Any] = None,
        extractor: Optional[Any] = None,
        approved_paths: Optional[Any] = None
    ):
        self.config = config
        self.extractor = extractor
        self.approved_paths = approved_paths
        default_dl = os.path.join(os.path.expanduser("~"), "Downloads", "OFME")
        self.download_path = download_path or default_dl
        try:
            os.makedirs(self.download_path, exist_ok=True)
        except Exception as e:
            print(f"[Downloader] Path error creating '{self.download_path}': {e}. Falling back to default: '{default_dl}'", flush=True)
            self.download_path = default_dl
            try:
                os.makedirs(self.download_path, exist_ok=True)
            except Exception as e2:
                print(f"[Downloader] Warning creating fallback directory: {e2}", flush=True)
        self.max_concurrency = max_concurrency
        self.jobs: Dict[str, DownloadJob] = {}
        self._queue: List[str] = []
        self._active_workers: List[threading.Thread] = []
        self._lock = threading.Lock()
        self._callback: Optional[Callable] = None
        self._job_counter = 1

    def set_callback(self, callback: Callable):
        self._callback = callback

    def _notify(self, job_data: Any):
        if self._callback:
            try:
                if isinstance(job_data, DownloadJob):
                    self._callback(job_data.to_dict())
                elif isinstance(job_data, dict):
                    self._callback(job_data)
            except Exception as e:
                print(f"[Downloader] Callback error: {e}", flush=True)

    @staticmethod
    def _job_match_key(filename: str, meta: Optional[Dict[str, Any]]) -> tuple:
        m = meta or {}
        title = re.sub(r'[^a-zA-Z0-9]', '', str(m.get("title") or "").strip().lower())
        part_index = m.get("part_index")
        job_type = str(m.get("type") or "main").strip().lower()
        return (title, str(part_index) if part_index is not None else "", job_type)

    def add_job(self, url: str, filename: Optional[str] = None, meta: Optional[Dict[str, Any]] = None) -> str:
        filename = sanitize_filename(filename or os.path.basename(url.split("?")[0]) or "download.bin")
        dest_file = os.path.join(self.download_path, filename)
        norm_dest = os.path.normpath(dest_file).lower()
        meta_dict = dict(meta) if meta else {}
        new_key = self._job_match_key(filename, meta_dict)

        with self._lock:
            # First purge any cancelled jobs from self.jobs and self._queue
            cancelled_ids = [jid for jid, j in self.jobs.items() if j.status == "cancelled" or j._cancel_flag]
            for cid in cancelled_ids:
                self.jobs.pop(cid, None)
                self._queue = [qid for qid in self._queue if qid != cid]

            # Prevent duplicate jobs when switching sources or re-queueing the same game/part
            existing_job = None
            for j in self.jobs.values():
                j_dest = os.path.normpath(j.dest_file).lower() if j.dest_file else ""
                if j_dest == norm_dest:
                    existing_job = j
                    break
                if new_key[0]:  # Only match by metadata key when title is present
                    if self._job_match_key(j.filename, j.meta) == new_key:
                        existing_job = j
                        break

            if existing_job is not None:
                job_id = existing_job.id
                if existing_job.url != url and existing_job.status != "completed":
                    existing_job._cancel_flag = True
                    existing_job._pause_event.set()
                    old_part = existing_job.dest_file + ".part"
                    if os.path.exists(old_part):
                        try:
                            os.remove(old_part)
                        except Exception:
                            pass
                elif existing_job.status != "completed":
                    existing_job._cancel_flag = True
                    existing_job._pause_event.set()

                self._queue = [qid for qid in self._queue if qid != job_id]
                job = DownloadJob(job_id, url, dest_file, filename, meta_dict)
                self.jobs[job_id] = job
                self._queue.append(job_id)
            else:
                job_id = f"job_{self._job_counter}"
                self._job_counter += 1
                job = DownloadJob(job_id, url, dest_file, filename, meta_dict)
                self.jobs[job_id] = job
                self._queue.append(job_id)

        title = meta_dict.get("title", filename)
        print(f"[Downloader] [{job_id}] Queued: '{title}' ({filename}) from {url}", flush=True)

        self._notify(job)
        self._check_queue()
        return job_id

    def get_job(self, job_id: Any) -> Optional[Dict[str, Any]]:
        job = self.jobs.get(str(job_id))
        return job.to_dict() if job else None

    def pause_job(self, job_id: Any) -> bool:
        job = self.jobs.get(str(job_id))
        if job and job.status in ("downloading", "connecting", "resolving"):
            job.status = "paused"
            job._pause_event.clear()
            print(f"[Downloader] [{job_id}] Paused.", flush=True)
            self._notify(job)
            return True
        return False

    def resume_job(self, job_id: Any) -> bool:
        job = self.jobs.get(str(job_id))
        if job and job.status == "paused":
            job.status = "downloading"
            job._pause_event.set()
            print(f"[Downloader] [{job_id}] Resumed.", flush=True)
            self._notify(job)
            return True
        return False

    def cancel_job(self, job_id: Any) -> bool:
        with self._lock:
            job = self.jobs.pop(str(job_id), None)
            self._queue = [qid for qid in self._queue if qid != str(job_id)]
            if job:
                job.status = "cancelled"
                job._cancel_flag = True
                job._pause_event.set()
        if job:
            part_file = job.dest_file + ".part"
            if os.path.exists(part_file):
                try:
                    os.remove(part_file)
                except Exception:
                    pass
            print(f"[Downloader] [{job_id}] Cancelled by user.", flush=True)
            self._notify(job)
            self._check_queue()
            return True
        return False

    def switch_job_source(
        self,
        job_id: str,
        new_host: str,
        part_urls: Optional[List[str]] = None,
        fix_url: Optional[str] = None,
        switch_all_parts: bool = True
    ) -> Dict[str, Any]:
        """Switches a paused/failed/queued download (or all parts of a multi-part game) to a different mirror host in-place."""
        switched_jobs: List[DownloadJob] = []
        with self._lock:
            target_job = self.jobs.get(str(job_id))
            if not target_job:
                return {"success": False, "error": "Download job not found"}

            if switch_all_parts and self._is_multipart_job(target_job):
                siblings = self._get_sibling_part_jobs_locked(target_job)
                jobs_to_switch = [sj for sj in siblings if sj.status != "completed"]
                if not jobs_to_switch:
                    jobs_to_switch = [target_job]
            else:
                jobs_to_switch = [target_job]

            for sj in jobs_to_switch:
                meta_type = str(sj.meta.get("type") or "").lower()
                new_url = None
                if meta_type == "fix":
                    new_url = fix_url
                else:
                    idx = None
                    if "part_index" in sj.meta:
                        try:
                            idx = int(sj.meta["part_index"])
                        except Exception:
                            idx = None
                    if idx is None:
                        m_type = re.search(r'main_part_(\d+)', meta_type)
                        if m_type:
                            idx = int(m_type.group(1))
                    if idx is None:
                        idx = 1

                    if isinstance(part_urls, list) and 0 <= (idx - 1) < len(part_urls):
                        new_url = part_urls[idx - 1]
                    elif isinstance(part_urls, list) and len(part_urls) == 1:
                        new_url = part_urls[0]
                    elif fix_url:
                        new_url = fix_url

                if not new_url or not str(new_url).strip().startswith("http"):
                    continue

                # Cancel the old job instance cleanly and remove its partial stream file
                sj._cancel_flag = True
                sj._pause_event.set()
                old_part = sj.dest_file + ".part"
                if os.path.exists(old_part):
                    try:
                        os.remove(old_part)
                    except Exception:
                        pass

                new_meta = dict(sj.meta)
                new_meta["host"] = new_host
                fresh_job = DownloadJob(sj.id, str(new_url).strip(), sj.dest_file, sj.filename, new_meta)
                fresh_job.status = "queued"
                fresh_job.eta = f"Switched to {new_host}"
                self.jobs[sj.id] = fresh_job
                if sj.id not in self._queue:
                    self._queue.append(sj.id)
                switched_jobs.append(fresh_job)

        for nj in switched_jobs:
            print(f"[Downloader] [{nj.id}] Switched source -> {new_host} ({nj.url})", flush=True)
            self._notify(nj)

        self._check_queue()
        if not switched_jobs:
            return {"success": False, "error": f"No compatible download URL found on {new_host}"}
        return {
            "success": True,
            "switched_count": len(switched_jobs),
            "job_ids": [j.id for j in switched_jobs],
            "host": new_host
        }

    def retry_job(self, job_id: Any, new_url: Optional[str] = None) -> bool:
        with self._lock:
            job = self.jobs.get(str(job_id))
            if not job:
                return False
            if new_url and str(new_url).strip().startswith("http"):
                job.url = str(new_url).strip()
            job.status = "queued"
            job.error_msg = ""
            job._cancel_flag = False
            job._pause_event.set()
            if job.id not in self._queue:
                self._queue.append(job.id)
            print(f"[Downloader] [{job.id}] Retrying download from: {job.url}", flush=True)
            self._notify(job)
        self._check_queue()
        return True

    def get_all_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [job.to_dict() for job in self.jobs.values() if job.status != "cancelled"]

    def _is_multipart_job(self, job: DownloadJob) -> bool:
        meta_type = str(job.meta.get("type") or "")
        if meta_type.startswith("main_part"):
            return True
        if job.meta.get("total_parts", 1) > 1:
            return True
        if re.search(r'[\._\-\s]part0*[0-9]+', job.filename, re.IGNORECASE):
            return True
        return False

    def _get_sibling_part_jobs_locked(self, job: DownloadJob) -> List[DownloadJob]:
        """
        Returns all sibling part jobs for the same multi-part game download.
        Must be called under self._lock or will operate on a snapshot.
        """
        if not self._is_multipart_job(job):
            return [job]

        title = (job.meta.get("title") or "").strip().lower()
        norm_title = re.sub(r'[^a-zA-Z0-9]', '', title)
        game_id = job.meta.get("game_id")

        siblings = []
        for j in self.jobs.values():
            if j.status == "cancelled" or j._cancel_flag:
                continue
            if not self._is_multipart_job(j):
                continue
            if game_id and j.meta.get("game_id") == game_id:
                siblings.append(j)
                continue
            j_title = (j.meta.get("title") or "").strip().lower()
            j_norm = re.sub(r'[^a-zA-Z0-9]', '', j_title)
            if norm_title and j_norm == norm_title:
                siblings.append(j)

        if not siblings:
            siblings = [job]

        def sort_key(sj: DownloadJob):
            if "part_index" in sj.meta:
                try:
                    return int(sj.meta["part_index"])
                except Exception:
                    pass
            sj_type = str(sj.meta.get("type") or "")
            m_type = re.search(r'main_part_(\d+)', sj_type)
            if m_type:
                return int(m_type.group(1))
            m_fn = re.search(r'[\._\-\s]part0*([0-9]+)', sj.filename, re.IGNORECASE)
            if m_fn:
                return int(m_fn.group(1))
            return 999

        siblings.sort(key=sort_key)

        # Deduplicate siblings by part index / dest_file
        deduped: List[DownloadJob] = []
        seen_keys = set()
        for sj in siblings:
            pkey = (sort_key(sj), os.path.normpath(sj.dest_file).lower() if sj.dest_file else sj.filename.lower())
            if pkey not in seen_keys:
                seen_keys.add(pkey)
                deduped.append(sj)
        return deduped

    def _check_queue(self):
        with self._lock:
            running_count = sum(1 for j in self.jobs.values() if j.status in ("resolving", "connecting", "downloading", "extracting"))
            while running_count < self.max_concurrency and self._queue:
                next_id = self._queue.pop(0)
                job = self.jobs.get(next_id)
                if job and job.status == "queued":
                    job.status = "resolving"
                    self._notify(job)
                    t = threading.Thread(target=self._download_worker, args=(job,), daemon=True)
                    self._active_workers.append(t)
                    t.start()
                    running_count += 1

    def _is_job_superseded(self, job: DownloadJob) -> bool:
        return bool(job._cancel_flag or self.jobs.get(job.id) is not job)

    def _download_worker(self, job: DownloadJob):
        if self._is_job_superseded(job):
            return
        # 0. Ensure filename and destination path are safe for Windows filesystems
        clean_fn = sanitize_filename(job.filename)
        clean_dest = os.path.join(os.path.dirname(job.dest_file) or self.download_path, clean_fn)
        old_part = job.dest_file + ".part"
        new_part = clean_dest + ".part"

        if job.dest_file != clean_dest:
            if os.path.exists(old_part) and old_part != new_part:
                try:
                    print(f"[Downloader] [{job.id}] Migrating partial download stream from {old_part} -> {new_part}", flush=True)
                    shutil.copyfile(old_part, new_part)
                    try: os.remove(old_part)
                    except Exception: pass
                except Exception as mig_err:
                    print(f"[Downloader] [{job.id}] Stream migration notice: {mig_err}", flush=True)
            job.filename = clean_fn
            job.dest_file = clean_dest

        title = job.meta.get("title", job.filename)
        print(f"\n[Downloader] [{job.id}] ==========================================", flush=True)
        print(f"[Downloader] [{job.id}] Starting download process for '{title}'", flush=True)
        print(f"[Downloader] [{job.id}] Input URL: {job.url}", flush=True)
        print(f"[Downloader] [{job.id}] Destination: {job.dest_file}", flush=True)

        # Security: Re-validate download URL against SSRF before resolving/connecting
        ok_url, url_err = validate_download_url(job.url)
        if not ok_url:
            if not self._is_job_superseded(job):
                job.status = "error"
                job.error_msg = f"Blocked download URL: {url_err}"
                print(f"[Downloader] [{job.id}] ERROR: {job.error_msg}", flush=True)
                self._notify(job)
            return

        # 1. Resolve host link to direct CDN download stream
        download_url = job.url
        resolved_cookies = None
        custom_token = self.config.get("gofile_token") if self.config else None

        job.status = "resolving"
        self._notify(job)

        try:
            from .resolver import LinkResolver, GoFileResolver
            resolver_cls = LinkResolver
        except Exception:
            try:
                from resolver import LinkResolver, GoFileResolver
                resolver_cls = LinkResolver
            except Exception:
                resolver_cls = None

        if resolver_cls:
            try:
                print(f"[Downloader] [{job.id}] Step 1/3: Resolving direct stream URL...", flush=True)
                resolved_url, resolved_name, cookies = resolver_cls.resolve_url(
                    job.url,
                    custom_gofile_token=custom_token,
                    game_name=title,
                    progress_callback=lambda msg: print(f"[Downloader] [{job.id}] {msg}", flush=True)
                )
                if resolved_url:
                    download_url = resolved_url
                    resolved_cookies = cookies
                    print(f"[Downloader] [{job.id}] Direct CDN stream URL: {download_url}", flush=True)
                if resolved_name and (
                    job.filename.endswith(".bin")
                    or not any(job.filename.lower().endswith(ext) for ext in [".rar", ".zip", ".7z", ".iso", ".tar", ".gz", ".exe"])
                    or job.filename == os.path.basename(job.url.split("?")[0])
                ):
                    job.filename = sanitize_filename(resolved_name)
                    job.dest_file = os.path.join(self.download_path, job.filename)
            except Exception as res_err:
                print(f"[Downloader] [{job.id}] Link resolution notice: {res_err}", flush=True)

        if "gofile.io/d/" in download_url:
            if not self._is_job_superseded(job):
                job.status = "error"
                job.error_msg = "GoFile connection timed out (server unreachable or blocked by ISP/VPN). Try 'Open Mirror'."
                print(f"[Downloader] [{job.id}] ERROR: {job.error_msg}", flush=True)
                self._notify(job)
            return

        if self._is_job_superseded(job):
            return

        job.status = "connecting"
        self._notify(job)
        print(f"[Downloader] [{job.id}] Step 2/3: Connecting to CDN stream...", flush=True)

        part_path = job.dest_file + ".part"
        last_time = time.time()
        last_bytes = 0
        last_milestone = 0

        try:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept": "*/*"
            }

            # If downloading from GoFile CDN, ensure authentication headers and cookies are attached
            if "gofile.io" in download_url:
                headers["Referer"] = "https://gofile.io/"
                token = None
                if resolved_cookies and "accountToken" in resolved_cookies:
                    token = resolved_cookies["accountToken"]
                elif custom_token:
                    token = custom_token
                else:
                    try:
                        from .resolver import GoFileResolver
                        token = GoFileResolver.get_token()
                    except Exception:
                        try:
                            from resolver import GoFileResolver
                            token = GoFileResolver.get_token()
                        except Exception:
                            pass
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                    if not resolved_cookies:
                        resolved_cookies = {}
                    resolved_cookies["accountToken"] = token

            # Fast check: If destination file already exists and is complete (e.g. previously downloaded), skip re-downloading!
            if os.path.exists(job.dest_file) and os.path.getsize(job.dest_file) > 1024 * 1024:
                dest_sz = os.path.getsize(job.dest_file)
                part_sz = os.path.getsize(part_path) if os.path.exists(part_path) else 0
                if dest_sz > part_sz:
                    if os.path.exists(part_path):
                        try: os.remove(part_path)
                        except Exception: pass
                    job.downloaded_bytes = dest_sz
                    job.total_bytes = dest_sz
                    job.progress = 100.0
                    job.speed_bytes = 0
                    job.status = "completed"
                    job.eta = "Done"
                    print(f"[Downloader] [{job.id}] Finalized archive already present ({dest_sz / (1024*1024):.2f} MB), skipping re-download to finalize.", flush=True)
                    self._notify(job)

            if job.progress < 100.0:
                if os.path.exists(part_path):
                    existing_size = os.path.getsize(part_path)
                    if existing_size > 0:
                        headers["Range"] = f"bytes={existing_size}-"
                        job.downloaded_bytes = existing_size
                        print(f"[Downloader] [{job.id}] Resuming from existing partial file: {existing_size} bytes ({existing_size / (1024*1024):.2f} MB)", flush=True)

                with requests.get(download_url, headers=headers, cookies=resolved_cookies, stream=True, timeout=30) as resp:
                    if resp.status_code not in (200, 206):
                        job.status = "error"
                        if resp.status_code == 403 and (
                            "cloudflare" in resp.headers.get("server", "").lower()
                            or resp.headers.get("cf-mitigated") == "challenge"
                            or "fileditch" in download_url.lower()
                        ):
                            job.error_msg = "Host blocked direct download (Cloudflare Challenge 403). Try PixelDrain or GoFile, or click 'Open Link'."
                        else:
                            job.error_msg = f"Server returned HTTP {resp.status_code}"
                        print(f"[Downloader] [{job.id}] ERROR: {job.error_msg}", flush=True)
                        self._notify(job)
                        return

                    # Check Content-Disposition for server-provided filename if not already an archive
                    cd = resp.headers.get("content-disposition", "")
                    if cd and "filename" in cd:
                        cd_m = re.search(r'filename\*?=(?:UTF-8\'\')?["\']?([^"\';]+)["\']?', cd, re.IGNORECASE)
                        if cd_m:
                            cd_fn = sanitize_filename(cd_m.group(1).strip())
                            if cd_fn and not job.filename.lower().endswith((".rar", ".zip", ".7z", ".iso")):
                                job.filename = cd_fn
                                job.dest_file = os.path.join(self.download_path, cd_fn)
                                print(f"[Downloader] [{job.id}] Updated destination filename from Content-Disposition: {cd_fn}", flush=True)

                    content_type = resp.headers.get("content-type", "").lower()
                    content_length = int(resp.headers.get("content-length", 0))
                    total_expected = job.downloaded_bytes + content_length

                    # Safety check: if server returned an HTML landing page instead of a game stream
                    if content_type.startswith("text/html") and (total_expected < 100000 or content_length == 0):
                        if os.path.exists(part_path):
                            try: os.remove(part_path)
                            except Exception: pass
                        job.status = "error"
                        job.error_msg = "Download link resolved to an HTML webpage rather than a direct archive stream. Check hoster link or token."
                        print(f"[Downloader] [{job.id}] ERROR: {job.error_msg}", flush=True)
                        self._notify(job)
                        return

                    job.total_bytes = total_expected
                    total_mb = job.total_bytes / (1024 * 1024)
                    print(f"[Downloader] [{job.id}] Connected! HTTP {resp.status_code} | Total Size: {total_mb:.2f} MB | Content-Type: {content_type}", flush=True)

                    job.status = "downloading"
                    self._notify(job)
                    print(f"[Downloader] [{job.id}] Step 3/3: Downloading data stream...", flush=True)

                    if self._is_job_superseded(job):
                        return

                    mode = "ab" if resp.status_code == 206 else "wb"
                    if resp.status_code == 200:
                        job.downloaded_bytes = 0
                    with open(part_path, mode) as f:
                        for chunk in resp.iter_content(chunk_size=65536):
                            if self._is_job_superseded(job):
                                if self.jobs.get(job.id) is job:
                                    job.status = "cancelled"
                                    self._notify(job)
                                print(f"[Downloader] [{job.id}] Download cancelled/replaced.", flush=True)
                                return

                            job._pause_event.wait()

                            if self._is_job_superseded(job):
                                return

                            if chunk:
                                f.write(chunk)
                                job.downloaded_bytes += len(chunk)
                                if job.total_bytes > 0:
                                    job.progress = (job.downloaded_bytes / job.total_bytes) * 100.0

                                # Calculate speed and ETA
                                now = time.time()
                                if now - last_time >= 0.5:
                                    delta_bytes = job.downloaded_bytes - last_bytes
                                    job.speed_bytes = int(delta_bytes / (now - last_time))
                                    last_bytes = job.downloaded_bytes
                                    last_time = now

                                    if job.speed_bytes > 0 and job.total_bytes > 0:
                                        remaining = max(0, job.total_bytes - job.downloaded_bytes)
                                        eta_secs = int(remaining / job.speed_bytes)
                                        mins, secs = divmod(eta_secs, 60)
                                        job.eta = f"{mins}m {secs}s"

                                    # Log milestone progress every 25%
                                    current_milestone = int(job.progress // 25) * 25
                                    if current_milestone > last_milestone and current_milestone < 100:
                                        last_milestone = current_milestone
                                        dl_mb = job.downloaded_bytes / (1024 * 1024)
                                        sp_mb = job.speed_bytes / (1024 * 1024)
                                        print(f"[Downloader] [{job.id}] Progress: {current_milestone}% ({dl_mb:.1f} MB / {total_mb:.1f} MB) @ {sp_mb:.2f} MB/s | ETA: {job.eta}", flush=True)

                                    self._notify(job)

                if self._is_job_superseded(job):
                    return

                try:
                    if os.path.exists(job.dest_file):
                        try: os.remove(job.dest_file)
                        except Exception: pass
                    os.replace(part_path, job.dest_file)
                except OSError as rename_err:
                    print(f"[Downloader] [{job.id}] os.replace notice ({rename_err}), falling back to safe file copy...", flush=True)
                    shutil.copyfile(part_path, job.dest_file)
                    try: os.remove(part_path)
                    except Exception: pass
                print(f"[Downloader] [{job.id}] Download SUCCESS: {job.dest_file} (100%)", flush=True)

            # Automated Extraction Workflow
            auto_extract = job.meta.get("auto_extract")
            if auto_extract is None:
                auto_extract = self.config.get("auto_extract", True) if self.config else True
            is_archive = job.dest_file.lower().endswith((".rar", ".zip", ".7z"))

            if not (auto_extract and self.extractor and is_archive):
                job.status = "completed"
                job.progress = 100.0
                job.speed_bytes = 0
                job.eta = "Done"
                print(f"[Downloader] [{job.id}] ==========================================\n", flush=True)
                self._notify(job)
            else:
                is_multipart = self._is_multipart_job(job)
                sibling_jobs = [job]
                should_proceed_extraction = True

                if is_multipart:
                    with self._lock:
                        sibling_jobs = self._get_sibling_part_jobs_locked(job)
                        if len(sibling_jobs) > 1:
                            # Check if another thread is already extracting this set
                            if any(sj.status == "extracting" for sj in sibling_jobs):
                                should_proceed_extraction = False
                            else:
                                failed_siblings = [
                                    sj for sj in sibling_jobs
                                    if sj.id != job.id and sj.status in ("error", "cancelled")
                                ]
                                if failed_siblings:
                                    job.status = "completed"
                                    job.progress = 100.0
                                    job.speed_bytes = 0
                                    job.eta = "Downloaded (Sibling part failed)"
                                    job.error_msg = "Cannot extract: one or more parts failed to download."
                                    print(f"[Downloader] [{job.id}] Sibling part failed. Extraction aborted for multi-part set.", flush=True)
                                    self._notify(job)
                                    should_proceed_extraction = False
                                else:
                                    pending_siblings = [
                                        sj for sj in sibling_jobs
                                        if sj.id != job.id and (
                                            (sj.status in ("queued", "resolving", "connecting", "downloading", "paused") and sj.progress < 100.0) or not os.path.exists(sj.dest_file)
                                        )
                                    ]
                                    if pending_siblings:
                                        job.status = "completed"
                                        job.progress = 100.0
                                        job.speed_bytes = 0
                                        job.eta = f"Downloaded (Waiting for {len(pending_siblings)} part(s))"
                                        print(f"[Downloader] [{job.id}] Part downloaded. Waiting for {len(pending_siblings)} other part(s) before extraction...", flush=True)
                                        self._notify(job)
                                        should_proceed_extraction = False
                                    else:
                                        # All parts are downloaded! Lock in extraction state for all siblings
                                        for sj in sibling_jobs:
                                            sj.status = "extracting"
                                            sj.progress = 100.0
                                            sj.speed_bytes = 0
                                            sj.eta = "Extracting multi-part archive..."
                                            self._notify(sj)

                if not should_proceed_extraction:
                    return

                if not is_multipart or len(sibling_jobs) <= 1:
                    job.status = "extracting"
                    job.progress = 100.0
                    job.speed_bytes = 0
                    job.eta = "Extracting..."
                    print(f"[Downloader] [{job.id}] Starting automated archive extraction for '{title}'...", flush=True)
                    self._notify(job)
                else:
                    print(f"[Downloader] [{job.id}] All {len(sibling_jobs)} parts downloaded! Starting extraction for '{title}'...", flush=True)

                # Determine if this is a fix or main game
                job_type = job.meta.get("type", "main")
                is_fix = (job_type == "fix") or ("fix" in job.filename.lower()) or ("_fix." in job.dest_file.lower())

                custom_extract_dir = job.meta.get("extract_dir") or job.meta.get("custom_location")

                # Check existing game install location from Data.json
                existing_location = None
                if self.config and hasattr(self.config, "data") and title:
                    norm_title = re.sub(r'[^a-zA-Z0-9]', '', title).lower()
                    for k, v in self.config.data.items():
                        k_norm = re.sub(r'[^a-zA-Z0-9]', '', k).lower()
                        if k.upper() == title.upper() or k_norm == norm_title:
                            existing_location = v.get("location")
                            break

                if not existing_location:
                    existing_location = job.meta.get("location")

                default_base = (
                    self.config.get("default_download_path") or
                    self.config.get("extract_path") or
                    os.path.join(os.path.expanduser("~"), "Games")
                ) if self.config else os.path.join(os.path.expanduser("~"), "Games")

                if custom_extract_dir:
                    extract_dir = custom_extract_dir
                elif is_fix:
                    # Patch must unpack directly inside the existing game directory
                    if existing_location and os.path.isdir(existing_location):
                        extract_dir = existing_location
                    else:
                        extract_dir = os.path.join(default_base, title)
                else:
                    # Main game / update:
                    if existing_location and os.path.isdir(existing_location):
                        parent_dir = os.path.dirname(os.path.normpath(existing_location))
                        extract_dir = parent_dir if (parent_dir and (os.path.exists(parent_dir) or len(parent_dir) <= 3)) else existing_location
                    else:
                        extract_dir = default_base

                # Multi-archive encapsulation for games requiring a unified folder (e.g. Forza Horizon 2 with Azimuth)
                if title and ("forza horizon 2" in title.lower() or "azimuth" in title.lower()):
                    norm_ed = os.path.normpath(extract_dir).lower()
                    if not (norm_ed.endswith("forza horizon 2") or norm_ed.endswith("forzahorizon2")):
                        extract_dir = os.path.join(extract_dir, title)

                origin_url_lower = str(job.meta.get("origin_url") or "").lower()
                archive_pwd = job.meta.get("archive_password")
                if not archive_pwd:
                    if "cracked-games.org" in origin_url_lower:
                        archive_pwd = "cracked-games.org"
                    elif "steamrip.com" in origin_url_lower:
                        archive_pwd = ""
                    elif (
                        "archive.org" in origin_url_lower
                        or "archive.org" in str(job.url).lower()
                        or "dropbox" in origin_url_lower
                        or "dropbox" in str(job.url).lower()
                        or (title and "forza horizon 2" in title.lower())
                    ):
                        archive_pwd = ""
                    else:
                        archive_pwd = self.config.get("rar_password", "online-fix.me") if self.config else "online-fix.me"

                delete_after = job.meta.get("auto_delete_archive")
                if delete_after is None:
                    delete_after = self.config.get("auto_delete_archive", True) if self.config else True

                print(f"[Downloader] [{job.id}] Destination folder: {extract_dir} (is_fix={is_fix}, delete_after={delete_after})", flush=True)

                # Security: Validate extraction destination against allowed library roots / existing game location
                ok_ed, ed_res = validate_extract_dir(
                    extract_dir,
                    self.config,
                    approved_registry=self.approved_paths,
                    existing_game_location=existing_location,
                )
                if not ok_ed:
                    for sj in sibling_jobs:
                        sj.status = "completed"
                        sj.progress = 100.0
                        sj.speed_bytes = 0
                        sj.eta = "Done (Extraction Blocked)"
                        sj.error_msg = f"Extraction blocked: {ed_res}"
                        self._notify(sj)
                    print(f"[Downloader] [{job.id}] Extraction blocked: {ed_res}", flush=True)
                    print(f"[Downloader] [{job.id}] ==========================================\n", flush=True)
                    return
                extract_dir = ed_res

                def on_extract_progress(info):
                    pass

                is_fh2 = bool(job.meta.get("is_fh2") or (title and ("forza horizon 2" in title.lower() or "azimuth" in title.lower())))

                all_success = False
                last_res = {}

                if is_multipart and len(sibling_jobs) > 1:
                    if is_fh2:
                        # Extract each sibling archive sequentially
                        all_success = True
                        for sj in sibling_jobs:
                            sj.status = "extracting"
                            sj.eta = f"Extracting {sj.filename}..."
                            self._notify(sj)
                            res = self.extractor.extract_archive(
                                archive_path=sj.dest_file,
                                extract_dir=extract_dir,
                                password=archive_pwd,
                                delete_after=delete_after,
                                game_title=title,
                                is_fix=False,
                                progress_cb=on_extract_progress
                            )
                            last_res = res
                            if not res.get("success"):
                                all_success = False
                                break
                    else:
                        # Standard multi-part game: extract ONLY Part 1
                        part1_job = sibling_jobs[0]
                        print(f"[Downloader] [{job.id}] Extracting primary volume: {part1_job.dest_file} (handles all parts)", flush=True)
                        res = self.extractor.extract_archive(
                            archive_path=part1_job.dest_file,
                            extract_dir=extract_dir,
                            password=archive_pwd,
                            delete_after=delete_after,
                            game_title=title,
                            is_fix=is_fix,
                            progress_cb=on_extract_progress
                        )
                        last_res = res
                        all_success = bool(res.get("success"))

                        # Multi-part cleanup: delete all remaining part archives if delete_after is enabled
                        if all_success and delete_after:
                            for sj in sibling_jobs:
                                if os.path.exists(sj.dest_file):
                                    try:
                                        os.remove(sj.dest_file)
                                        print(f"[Downloader] Cleaned up multi-part archive: {sj.dest_file}", flush=True)
                                    except Exception as del_err:
                                        print(f"[Downloader] Notice: Could not remove archive {sj.dest_file}: {del_err}", flush=True)
                else:
                    # Single archive extraction
                    res = self.extractor.extract_archive(
                        archive_path=job.dest_file,
                        extract_dir=extract_dir,
                        password=archive_pwd,
                        delete_after=delete_after,
                        game_title=title,
                        is_fix=is_fix,
                        progress_cb=on_extract_progress
                    )
                    last_res = res
                    all_success = bool(res.get("success"))

                if all_success:
                    target_game_dir = last_res.get("game_dir") or last_res.get("extract_dir")
                    exe_path = last_res.get("exe_path")
                    for sj in sibling_jobs:
                        sj.status = "completed"
                        sj.progress = 100.0
                        sj.speed_bytes = 0
                        sj.eta = "Installed / Ready"
                        sj.meta["extracted_dir"] = target_game_dir
                        sj.meta["exe_path"] = exe_path
                        self._notify(sj)

                    # Automatically record in installed games catalog
                    if self.config and hasattr(self.config, "data") and title:
                        key = title.upper()
                        existing_record = self.config.data.get(key, {})
                        existing_record["downloaded"] = True
                        existing_record["location"] = target_game_dir
                        if job.meta.get("version"):
                            existing_record["version"] = job.meta.get("version")
                        if exe_path:
                            existing_record["exe_path"] = exe_path
                        self.config.data[key] = existing_record
                        self.config.save()
                        print(f"[Downloader] [{job.id}] Game '{title}' marked as installed at: {target_game_dir}", flush=True)

                    print(f"[Downloader] [{job.id}] Extraction SUCCESS: {target_game_dir}", flush=True)
                    print(f"[Downloader] [{job.id}] ==========================================\n", flush=True)
                else:
                    for sj in sibling_jobs:
                        sj.status = "completed"
                        sj.progress = 100.0
                        sj.speed_bytes = 0
                        sj.eta = "Done (Extraction Failed)"
                        sj.error_msg = f"Extraction notice: {last_res.get('error')}"
                        self._notify(sj)
                    print(f"[Downloader] [{job.id}] Extraction error: {last_res.get('error')}", flush=True)
                    print(f"[Downloader] [{job.id}] ==========================================\n", flush=True)



        except Exception as e:
            if not self._is_job_superseded(job):
                job.status = "error"
                job.error_msg = str(e)
                print(f"[Downloader] [{job.id}] EXCEPTION: {job.error_msg}", flush=True)
                self._notify(job)
        finally:
            self._check_queue()
