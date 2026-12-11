"""Find in Video over NVR recordings.

The user uploads a photo, picks cameras and a date/time window. For each camera this module asks
the NVR which recordings exist in the window, downloads them in short pieces (Hikvision ISAPI
download runs ~100x faster than real-time playback), runs the existing ML video search on each
piece, cuts 2-5 s clips around matches and deletes the piece before fetching the next one, so a
long search never holds more than one piece on disk.

NVR clocks are often wrong. The NVR's own clock is read once per job and every time is shifted by
that offset: the user searches and sees real (server) time; the NVR is asked in its own time.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape

import requests
from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone
from requests.auth import HTTPDigestAuth

from . import job_store
from .video_clips import _ffmpeg, cut_clip, save_job_dir, save_preview_jpeg

logger = logging.getLogger(__name__)

SUPPORTED_BRANDS = frozenset({"hikvision"})
_NVR_TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"  # Hikvision search/playback use NVR local time with a literal Z
_PLAYBACK_FMT = "%Y%m%dT%H%M%SZ"


class NvrSearchError(Exception):
    pass


class JobCancelled(Exception):
    pass


def _setting(name: str, default):
    return type(default)(getattr(settings, name, default))


def max_hours() -> float:
    return _setting("FIND_IN_NVR_MAX_HOURS", 24.0)


def max_cameras() -> int:
    return _setting("FIND_IN_NVR_MAX_CAMERAS", 16)


def max_camera_hours() -> float:
    """Cameras x hours in one search (16 cameras x 24 h would take many hours to scan)."""
    return _setting("FIND_IN_NVR_MAX_CAMERA_HOURS", 24.0)


def piece_minutes() -> float:
    return max(2.0, _setting("FIND_IN_NVR_PIECE_MINUTES", 15.0))


def min_free_gb() -> float:
    return _setting("FIND_IN_NVR_MIN_FREE_GB", 5.0)


def max_matches() -> int:
    return _setting("FIND_IN_NVR_MAX_MATCHES", 200)


# ---------------------------------------------------------------------------------------------
# Hikvision ISAPI
# ---------------------------------------------------------------------------------------------


@dataclass
class Recording:
    start: datetime  # NVR local time, naive
    end: datetime


class HikvisionRecorder:
    def __init__(self, nvr, *, timeout: float = 15.0):
        self.nvr = nvr
        self.timeout = timeout
        port = int(getattr(nvr, "http_port", 0) or 80)
        self.base = f"http://{nvr.ip_address}:{port}"
        self.auth = HTTPDigestAuth(nvr.username or "admin", nvr.password or "")

    def _get(self, path: str) -> requests.Response:
        return requests.get(self.base + path, auth=self.auth, timeout=self.timeout)

    def clock_offset(self) -> timedelta:
        """NVR wall clock minus server wall clock (both local, naive)."""
        res = self._get("/ISAPI/System/time")
        if res.status_code == 401:
            raise NvrSearchError(f"{self.nvr.name}: the NVR rejected the saved username/password.")
        if res.status_code != 200:
            raise NvrSearchError(f"{self.nvr.name}: could not read the NVR clock (HTTP {res.status_code}).")
        match = re.search(r"<localTime>([^<]+)</localTime>", res.text)
        if not match:
            raise NvrSearchError(f"{self.nvr.name}: the NVR did not report its clock.")
        nvr_now = datetime.fromisoformat(match.group(1).strip()[:19])
        server_now = timezone.localtime().replace(tzinfo=None)
        return timedelta(seconds=round((nvr_now - server_now).total_seconds()))

    @staticmethod
    def track_id(channel: int) -> int:
        return int(channel) * 100 + 1  # main stream recording

    def find_recordings(self, channel: int, start: datetime, end: datetime) -> list[Recording]:
        """Recordings of a channel overlapping [start, end) in NVR time, merged and clipped."""
        found: list[Recording] = []
        position = 0
        search_id = str(uuid.uuid4())
        for _page in range(50):
            body = (
                '<?xml version="1.0" encoding="UTF-8"?><CMSearchDescription>'
                f"<searchID>{search_id}</searchID>"
                f"<trackList><trackID>{self.track_id(channel)}</trackID></trackList>"
                "<timeSpanList><timeSpan>"
                f"<startTime>{start.strftime(_NVR_TIME_FMT)}</startTime>"
                f"<endTime>{end.strftime(_NVR_TIME_FMT)}</endTime>"
                "</timeSpan></timeSpanList>"
                f"<maxResults>50</maxResults><searchResultPostion>{position}</searchResultPostion>"
                "<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com</metadataDescriptor></metadataList>"
                "</CMSearchDescription>"
            )
            res = requests.post(
                self.base + "/ISAPI/ContentMgmt/search", data=body, auth=self.auth, timeout=self.timeout
            )
            if res.status_code != 200:
                raise NvrSearchError(f"{self.nvr.name}: recording search failed (HTTP {res.status_code}).")
            items = re.findall(
                r"<searchMatchItem>.*?<startTime>([^<]+)</startTime>\s*<endTime>([^<]+)</endTime>",
                res.text,
                flags=re.S,
            )
            for raw_s, raw_e in items:
                found.append(Recording(_parse_nvr_time(raw_s), _parse_nvr_time(raw_e)))
            status = re.search(r"<responseStatusStrg>([^<]+)<", res.text)
            if not items or not status or status.group(1).strip().upper() != "MORE":
                break
            position += len(items)
        return merge_recordings(found, start, end)

    def download(
        self,
        channel: int,
        start: datetime,
        end: datetime,
        dest: Path,
        *,
        should_stop: Callable[[], bool] = lambda: False,
    ) -> int:
        uri = (
            f"rtsp://{self.nvr.ip_address}/Streaming/tracks/{self.track_id(channel)}/"
            f"?starttime={start.strftime(_PLAYBACK_FMT)}&endtime={end.strftime(_PLAYBACK_FMT)}"
        )
        body = (
            '<?xml version="1.0" encoding="UTF-8"?><downloadRequest>'
            f"<playbackURI>{escape(uri)}</playbackURI></downloadRequest>"
        )
        size = 0
        with requests.get(
            self.base + "/ISAPI/ContentMgmt/download",
            data=body,
            auth=self.auth,
            stream=True,
            timeout=(self.timeout, 120),
        ) as res:
            if res.status_code != 200:
                raise NvrSearchError(f"{self.nvr.name}: download failed (HTTP {res.status_code}).")
            with dest.open("wb") as out:
                for chunk in res.iter_content(1 << 20):
                    if should_stop():
                        raise JobCancelled()
                    out.write(chunk)
                    size += len(chunk)
        return size


def _parse_nvr_time(raw: str) -> datetime:
    return datetime.fromisoformat(raw.strip().rstrip("Z")[:19])


def merge_recordings(items: list[Recording], start: datetime, end: datetime) -> list[Recording]:
    """Clip to [start, end), sort, and merge touching/overlapping recordings."""
    clipped = sorted(
        (Recording(max(r.start, start), min(r.end, end)) for r in items if r.end > start and r.start < end),
        key=lambda r: r.start,
    )
    merged: list[Recording] = []
    for rec in clipped:
        if rec.end <= rec.start:
            continue
        if merged and rec.start <= merged[-1].end + timedelta(seconds=2):
            merged[-1].end = max(merged[-1].end, rec.end)
        else:
            merged.append(Recording(rec.start, rec.end))
    return merged


def split_pieces(recordings: list[Recording], minutes: float) -> list[Recording]:
    step = timedelta(minutes=minutes)
    pieces: list[Recording] = []
    for rec in recordings:
        cursor = rec.start
        while cursor < rec.end:
            stop = min(rec.end, cursor + step)
            if (stop - cursor).total_seconds() >= 3:
                pieces.append(Recording(cursor, stop))
            cursor = stop
    return pieces


def get_recorder(nvr):
    brand = (getattr(nvr, "brand", "") or "").strip().lower()
    if brand not in SUPPORTED_BRANDS:
        raise NvrSearchError(f"{nvr.name}: searching recordings is supported on Hikvision NVRs only (this one is {brand or 'unknown'}).")
    if not (nvr.password or "").strip():
        raise NvrSearchError(f"{nvr.name}: no NVR password is saved.")
    return HikvisionRecorder(nvr)


# ---------------------------------------------------------------------------------------------
# Job
# ---------------------------------------------------------------------------------------------


def _remux(src: Path, dest: Path) -> bool:
    """NVR download (MPEG-PS) -> seekable MP4 without re-encoding."""
    exe = _ffmpeg()
    if not exe:
        return False
    cmd = [exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-fflags", "+genpts",
           "-i", str(src), "-map", "0:v:0", "-c", "copy", "-an", "-movflags", "+faststart", str(dest)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 0


def _safe_unlink(path: Path, *, retry: bool = True) -> None:
    """Delete a work file. On Windows the ML service may still hold it open (e.g. the search was
    stopped mid-piece); then keep retrying in the background instead of failing the job."""
    try:
        path.unlink(missing_ok=True)
        return
    except OSError:
        if not retry:
            return

    def _later() -> None:
        for _ in range(240):  # up to ~2 h: an ML scan of one piece always ends before that
            time.sleep(30)
            try:
                path.unlink(missing_ok=True)
                return
            except OSError:
                continue

    threading.Thread(target=_later, daemon=True, name=f"nvr-search-cleanup-{path.name}").start()


def _free_gb(path: Path) -> float:
    try:
        return shutil.disk_usage(path).free / (1024 ** 3)
    except OSError:
        return 1e9


def _fmt_offset(delta: timedelta) -> str:
    secs = abs(int(delta.total_seconds()))
    days, rest = divmod(secs, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = []
    if days:
        parts.append(f"{days} day{'s' if days != 1 else ''}")
    if hours:
        parts.append(f"{hours} h")
    if minutes or not parts:
        parts.append(f"{minutes} min")
    return " ".join(parts) + (" behind" if delta.total_seconds() < 0 else " ahead")


def _aware(naive: datetime) -> str:
    return timezone.make_aware(naive, timezone.get_current_timezone()).isoformat()


class _Job:
    def __init__(self, folder: Path, params: dict[str, Any]):
        self.folder = folder
        self.params = params
        self.job_id = folder.name
        self.clip_seconds = float(params.get("clip_seconds") or 4)
        self.window_start: datetime = params["start"]
        self.window_end: datetime = params["end"]
        self.matches: list[dict[str, Any]] = []
        self.cameras: list[dict[str, Any]] = []
        self.warnings: list[str] = []
        self.query: dict[str, Any] = {}
        self.total_seconds = 0.0
        self.done_seconds = 0.0
        self.frames_scanned = 0
        self.clip_index = 0
        self.piece_index = 0

    # -- status ---------------------------------------------------------------------------------
    def cancelled(self) -> bool:
        return (self.folder / "cancel").exists()

    def _result(self) -> dict[str, Any]:
        matches = sorted(self.matches, key=lambda m: m["peak_at"])
        return {
            "job_id": self.job_id,
            "source": "nvr",
            "window": {"start": _aware(self.window_start), "end": _aware(self.window_end)},
            "query": self.query,
            "cameras": self.cameras,
            "segments": matches,
            "hit_count": sum(int(m.get("hit_count") or 0) for m in matches),
            "frames_scanned": self.frames_scanned,
            "scanned_seconds": round(self.done_seconds, 1),
            "recorded_seconds": round(self.total_seconds, 1),
            "warnings": self.warnings,
        }

    def write(self, status: str, message: str, progress: int | None = None, **extra) -> None:
        if progress is None:
            frac = self.done_seconds / self.total_seconds if self.total_seconds > 0 else 0.0
            progress = 5 + int(frac * 93)
        row = {
            "job_id": self.job_id,
            "status": status,
            "progress": max(0, min(100, int(progress))),
            "message": message,
            "owner_id": self.params.get("owner_id"),
            "result": self._result(),
            **extra,
        }
        try:
            job_store.write_status(self.folder, row)
        except OSError:
            if status in ("queued", "running"):
                logger.warning("NVR search %s: progress update skipped (status file busy)", self.job_id)
                return
            raise

    # -- work -----------------------------------------------------------------------------------
    def run(self) -> None:
        from cameras.models import Camera

        close_old_connections()
        cams = list(
            Camera.objects.select_related("nvr").filter(pk__in=self.params["camera_ids"]).order_by("nvr_id", "channel")
        )
        plan: list[tuple[Any, Any, timedelta, list[Recording]]] = []
        offsets: dict[int, timedelta] = {}
        self.write("running", "Asking the NVR for recordings", progress=2)
        for cam in cams:
            if self.cancelled():
                raise JobCancelled()
            entry = {"id": cam.pk, "name": cam.name, "nvr": cam.nvr.name, "channel": cam.channel,
                     "recorded_seconds": 0.0, "scanned_seconds": 0.0, "matches": 0, "note": ""}
            self.cameras.append(entry)
            try:
                recorder = get_recorder(cam.nvr)
                if cam.nvr_id not in offsets:
                    offsets[cam.nvr_id] = recorder.clock_offset()
                    if abs(offsets[cam.nvr_id].total_seconds()) >= 60:
                        self.warnings.append(
                            f"{cam.nvr.name} clock is {_fmt_offset(offsets[cam.nvr_id])}. "
                            "Times were corrected automatically; set the NVR clock to fix it for good."
                        )
                offset = offsets[cam.nvr_id]
                recs = recorder.find_recordings(cam.channel, self.window_start + offset, self.window_end + offset)
            except (NvrSearchError, requests.RequestException) as exc:
                entry["note"] = str(exc) if isinstance(exc, NvrSearchError) else f"NVR not reachable ({cam.nvr.ip_address})."
                continue
            seconds = sum((r.end - r.start).total_seconds() for r in recs)
            entry["recorded_seconds"] = round(seconds, 1)
            if not recs:
                entry["note"] = "No recording in this time range."
                continue
            self.total_seconds += seconds
            plan.append((cam, recorder, offset, recs))
        close_old_connections()

        if not plan:
            self.write("done", "No recordings found in this time range", progress=100)
            return

        for cam, recorder, offset, recs in plan:
            entry = next(c for c in self.cameras if c["id"] == cam.pk)
            for piece in split_pieces(recs, piece_minutes()):
                if self.cancelled():
                    raise JobCancelled()
                if len(self.matches) >= max_matches():
                    self.warnings.append(f"Stopped after {max_matches()} matches; narrow the time range or cameras.")
                    self.write("done", "Done (match limit reached)", progress=100)
                    return
                if _free_gb(self.folder) < min_free_gb():
                    raise NvrSearchError("Not enough free disk space to download recordings.")
                self._scan_piece(cam, recorder, offset, piece, entry)
        self.write("done", "Done", progress=100)

    def _scan_piece(self, cam, recorder: HikvisionRecorder, offset: timedelta, piece: Recording, entry: dict) -> None:
        from .client import MLServiceError, ml_poll_video_search, ml_start_video_search

        real_start = piece.start - offset
        length = (piece.end - piece.start).total_seconds()
        label = f"{cam.name}: {real_start:%H:%M}–{(piece.end - offset):%H:%M}"
        self.piece_index += 1
        raw = self.folder / f"piece_{self.piece_index:04d}.ps"
        video = self.folder / f"piece_{self.piece_index:04d}.mp4"
        try:
            self.write("running", f"Downloading {label}")
            try:
                recorder.download(cam.channel, piece.start, piece.end, raw, should_stop=self.cancelled)
            except requests.RequestException as exc:
                raise NvrSearchError(f"{cam.name}: download interrupted ({exc.__class__.__name__}).") from exc
            if not _remux(raw, video):
                raise NvrSearchError(f"{cam.name}: the downloaded recording could not be read (is ffmpeg installed?).")
            _safe_unlink(raw)

            self.write("running", f"Searching {label}")
            started = ml_start_video_search(
                image_path=str(self.folder / "query_upload.jpg"),
                video_path=str(video),
                face_threshold=float(self.params.get("face_threshold") or 0.45),
                reid_threshold=float(self.params.get("reid_threshold") or 0.88),
                sample_fps=float(self.params.get("sample_fps") or 0),
                clip_seconds=self.clip_seconds,
            )
            ml_job = str(started.get("job_id") or "").strip()
            if not ml_job:
                raise MLServiceError("AI engine did not return a search job id.", 503)
            base_done = self.done_seconds
            while True:
                if self.cancelled():
                    raise JobCancelled()
                row = ml_poll_video_search(ml_job)
                state = str(row.get("status") or "")
                if state == "done":
                    result = row.get("result") if isinstance(row.get("result"), dict) else {}
                    break
                if state == "error":
                    raise MLServiceError(str(row.get("error") or row.get("message") or "Search failed."), 400)
                pct = max(0, min(100, int(row.get("progress") or 0)))
                self.done_seconds = base_done + length * pct / 100.0
                self.write("running", f"Searching {label} ({pct}%)")
                time.sleep(2.0)

            self._collect(cam, real_start, video, result, entry)
            self.frames_scanned += int((result.get("video") or {}).get("frames_scanned") or 0)
        except NvrSearchError as exc:
            entry["note"] = str(exc)
        finally:
            _safe_unlink(raw)
            _safe_unlink(video)
            entry["scanned_seconds"] = round(entry["scanned_seconds"] + length, 1)
            self.done_seconds = min(self.total_seconds, sum(c["scanned_seconds"] for c in self.cameras))

    def _collect(self, cam, real_start: datetime, video: Path, result: dict, entry: dict) -> None:
        query = result.get("query") if isinstance(result.get("query"), dict) else {}
        if not self.query and query:
            preview = save_preview_jpeg(self.folder, "query.jpg", query.get("preview_jpeg_b64") or "")
            self.query = {k: v for k, v in query.items() if k != "preview_jpeg_b64"}
            self.query["preview_url"] = preview
        for segment in result.get("segments") or []:
            if not isinstance(segment, dict) or len(self.matches) >= max_matches():
                continue
            self.clip_index += 1
            n = self.clip_index
            start = float(segment.get("start_sec") or 0)
            end = float(segment.get("end_sec") or start)
            peak = float(segment.get("peak_t_sec") or start)
            duration = max(2.0, min(5.0, end - start if end > start else self.clip_seconds))
            clip_name = f"clip_{n:03d}.mp4"
            clipped = cut_clip(str(video), str(self.folder / clip_name), start, duration)
            item = {k: v for k, v in segment.items() if k != "preview_jpeg_b64"}
            item.update(
                camera_id=cam.pk,
                camera_name=cam.name,
                nvr_name=cam.nvr.name,
                channel=cam.channel,
                start_at=_aware(real_start + timedelta(seconds=start)),
                end_at=_aware(real_start + timedelta(seconds=start + duration)),
                peak_at=_aware(real_start + timedelta(seconds=peak)),
                preview_url=save_preview_jpeg(self.folder, f"preview_{n:03d}.jpg", segment.get("preview_jpeg_b64") or ""),
                clip_url=f"/media/video_search/{self.folder.name}/{clip_name}" if clipped else "",
                clip_seconds=round(duration, 2),
            )
            self.matches.append(item)
            entry["matches"] += 1


def _run(folder: Path, params: dict[str, Any]) -> None:
    job = _Job(folder, params)
    job_store.mark_active(job.job_id, True)
    try:
        job.run()
    except JobCancelled:
        job.write("done", "Stopped by user", progress=100, cancelled=True)
    except Exception as exc:  # report every failure on the job, never kill the thread silently
        logger.exception("NVR video search %s failed", job.job_id)
        message = str(exc) or exc.__class__.__name__
        job.write("error", message, progress=100, error=message)
    finally:
        job_store.mark_active(job.job_id, False)
        for name in ("query_upload.jpg", "cancel"):
            _safe_unlink(folder / name, retry=False)
        for leftover in folder.glob("piece_*"):
            _safe_unlink(leftover)
        close_old_connections()


def validate_request(user, camera_ids: list[int], start: datetime, end: datetime) -> list:
    """Cameras the user may search, or raise NvrSearchError with a message for the user."""
    from cameras.access import camera_location_scope, camera_scope_q
    from cameras.models import Camera

    if end <= start:
        raise NvrSearchError("End time must be after start time.")
    hours = (end - start).total_seconds() / 3600
    if hours > max_hours() + 1e-6:
        raise NvrSearchError(f"Search at most {max_hours():g} hours at a time.")
    if start > timezone.localtime().replace(tzinfo=None) + timedelta(minutes=1):
        raise NvrSearchError("Start time is in the future.")
    ids = sorted({int(i) for i in camera_ids})
    if not ids:
        raise NvrSearchError("Select at least one camera.")
    if len(ids) > max_cameras():
        raise NvrSearchError(f"Select at most {max_cameras()} cameras.")
    if len(ids) * hours > max_camera_hours() + 1e-6:
        raise NvrSearchError(
            f"Too much video: {len(ids)} cameras x {hours:g} h. Keep cameras x hours at or below "
            f"{max_camera_hours():g} (for example {max_cameras()} cameras over "
            f"{max_camera_hours() / max_cameras():g} h, or 1 camera over {min(max_hours(), max_camera_hours()):g} h)."
        )
    cams = list(
        Camera.objects.select_related("nvr")
        .filter(pk__in=ids, is_active=True)
        .filter(camera_scope_q(camera_location_scope(user)))
    )
    if len(cams) != len(ids):
        raise NvrSearchError("One or more selected cameras were not found.")
    for cam in cams:
        get_recorder(cam.nvr)  # brand + password check
    return cams


def start_job(image_file, params: dict[str, Any], *, owner_id=None) -> dict[str, Any]:
    from .video_search_jobs import save_upload

    folder = save_job_dir()
    save_upload(image_file, folder / "query_upload.jpg")
    params = {**params, "owner_id": owner_id}
    payload = {"job_id": folder.name, "status": "queued", "progress": 1, "message": "Starting NVR search…"}
    job_store.write_status(folder, {**payload, "owner_id": owner_id})
    threading.Thread(target=_run, args=(folder, params), daemon=True, name=f"nvr-video-search-{folder.name}").start()
    return payload


def request_cancel(job_id: str) -> bool:
    folder = Path(settings.MEDIA_ROOT) / "video_search" / job_id
    if not folder.is_dir():
        return False
    (folder / "cancel").touch()
    return True
