"""RTSP → MJPEG helpers (ffmpeg must be on PATH or FFMPEG_PATH in .env)."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from typing import Iterator


def resolve_ffmpeg_path() -> str | None:
    import sys

    from django.conf import settings

    custom = getattr(settings, "FFMPEG_PATH", "").strip()
    if custom and os.path.isfile(custom):
        if sys.platform == "win32" or not custom.lower().endswith(".exe"):
            if os.access(custom, os.X_OK):
                return custom
    found = shutil.which("ffmpeg")
    if found:
        return found
    return None


def ffmpeg_available() -> bool:
    return resolve_ffmpeg_path() is not None


def ffmpeg_path() -> str:
    path = resolve_ffmpeg_path()
    if not path:
        raise FileNotFoundError(
            "ffmpeg not found. Place ffmpeg in tools/ffmpeg/bin/ inside the project "
            "or set FFMPEG_PATH in backend/.env."
        )
    return path


def rtsp_input_extra() -> list[str]:
    """RTSP input flags with a socket timeout so a dead NVR never hangs ffmpeg forever."""
    timeout_us = os.getenv("FFMPEG_STIMEOUT_US", "10000000").strip() or "10000000"
    timeout_flag = os.getenv("FFMPEG_TIMEOUT_FLAG", "timeout").strip().lstrip("-") or "timeout"
    threads = os.getenv("FFMPEG_THREADS", "1").strip() or "1"
    return [
        "-threads",
        threads,
        "-rtsp_transport",
        "tcp",
        f"-{timeout_flag}",
        timeout_us,
        "-fflags",
        "+discardcorrupt+genpts",
        "-flags",
        "low_delay",
        "-err_detect",
        "ignore_err",
    ]


# ——— GPU (NVDEC/NVENC) acceleration — same convention as ml_services/live_stream.py:
# GPU is used whenever available; set ML_RTSP_NVDEC=false / ML_FFMPEG_NVENC=false to force CPU. ———

_gpu_cuda_support: bool | None = None
_gpu_nvenc_support: bool | None = None

_NVENC_PRESET_MAP = {
    "ultrafast": "p1",
    "superfast": "p2",
    "veryfast": "p3",
    "faster": "p3",
    "fast": "p3",
    "medium": "p4",
    "slow": "p5",
    "slower": "p6",
    "veryslow": "p7",
}


def _cuda_device_index() -> str:
    raw = (os.getenv("ML_DEVICE", "0") or "0").strip().lower()
    if raw == "cpu":
        return "0"
    if raw.startswith("cuda:"):
        return raw.split(":", 1)[1] or "0"
    return raw if raw.isdigit() else "0"


def _ffmpeg_probe(exe: str, *flag: str) -> str:
    try:
        proc = subprocess.run([exe, "-hide_banner", *flag], capture_output=True, text=True, timeout=8)
        return f"{proc.stdout or ''}\n{proc.stderr or ''}".lower()
    except Exception:
        return ""


def use_nvdec() -> bool:
    """True when GPU RTSP/video decode (NVDEC) should be used — probed once, cached."""
    global _gpu_cuda_support
    val = os.getenv("ML_RTSP_NVDEC", os.getenv("FFMPEG_NVDEC", "true")).strip().lower()
    if val in ("0", "false", "no", "off"):
        return False
    if _gpu_cuda_support is None:
        exe = resolve_ffmpeg_path()
        _gpu_cuda_support = bool(exe) and "cuda" in _ffmpeg_probe(exe, "-hwaccels")
    return _gpu_cuda_support


def use_nvenc() -> bool:
    """True when GPU H.264 encode (NVENC) should be used — probed once, cached."""
    global _gpu_nvenc_support
    val = os.getenv("ML_FFMPEG_NVENC", os.getenv("FFMPEG_NVENC", "true")).strip().lower()
    if val in ("0", "false", "no", "off"):
        return False
    if _gpu_nvenc_support is None:
        exe = resolve_ffmpeg_path()
        _gpu_nvenc_support = bool(exe) and "h264_nvenc" in _ffmpeg_probe(exe, "-encoders")
    return _gpu_nvenc_support


def hwaccel_input_flags(device: str | None = None) -> list[str]:
    """CUDA decode flags to place before -i. Empty (CPU decode) when NVDEC is unavailable.

    ``device`` picks the GPU (nvidia-smi index); default is ML_DEVICE.
    """
    if not use_nvdec():
        return []
    dev = device if device is not None else _cuda_device_index()
    return ["-hwaccel", "cuda", "-hwaccel_device", str(dev), "-hwaccel_output_format", "cuda"]


# ——— Which GPU decodes the hub's own viewing streams (wall / high-quality view) ———
# They used to always land on GPU 0 and could fill it, starving that GPU's ML service.
# VIEW_STREAM_DECODE: "auto" (default) = local GPU with the most free memory, CPU when every
# GPU is above VIEW_STREAM_GPU_MAX_MEM_PCT; "cpu" = never use the GPU; "0", "1", … = fixed GPU.

_gpu_pick_lock = threading.Lock()
_gpu_pick_cache: tuple[float, list[tuple[int, int, int]]] = (0.0, [])


def _local_gpus() -> list[tuple[int, int, int]]:
    """[(index, used_mb, total_mb)] from nvidia-smi, cached for 10 s."""
    global _gpu_pick_cache
    with _gpu_pick_lock:
        at, rows = _gpu_pick_cache
        if rows and time.monotonic() - at < 10:
            return rows
        exe = shutil.which("nvidia-smi")
        out: list[tuple[int, int, int]] = []
        if exe:
            try:
                raw = subprocess.run(
                    [exe, "--query-gpu=index,memory.used,memory.total", "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=4,
                ).stdout
                for line in raw.splitlines():
                    parts = [x.strip() for x in line.split(",")]
                    if len(parts) == 3 and all(x.isdigit() for x in parts):
                        out.append((int(parts[0]), int(parts[1]), int(parts[2])))
            except Exception:
                out = []
        _gpu_pick_cache = (time.monotonic(), out)
        return out


def view_decode_device() -> str | None:
    """GPU index for a new viewing stream, or None to decode it on the CPU."""
    mode = (os.getenv("VIEW_STREAM_DECODE", "auto") or "auto").strip().lower()
    if mode == "cpu" or not use_nvdec():
        return None
    if mode.isdigit():
        return mode
    gpus = _local_gpus()
    if not gpus:
        return _cuda_device_index()  # no nvidia-smi: previous behaviour
    max_pct = float(os.getenv("VIEW_STREAM_GPU_MAX_MEM_PCT", "85") or 85)
    usable = [(total - used, idx) for idx, used, total in gpus if total and 100.0 * used / total < max_pct]
    if not usable:
        return None  # every GPU is nearly full: CPU decode instead of pushing one over
    return str(max(usable)[1])


def _decode_env() -> dict[str, str]:
    # Make CUDA device numbers match nvidia-smi's (the picker above uses nvidia-smi indices).
    return {**os.environ, "CUDA_DEVICE_ORDER": "PCI_BUS_ID"}


def gpu_aware_vf(cpu_filter: str | None) -> str | None:
    """
    Prefix a CPU -vf chain with hwdownload when NVDEC decode is active, since decoded
    frames stay on the GPU (hwaccel_output_format=cuda) and CPU filters/encoders (mjpeg,
    scale, libx264) cannot read them directly.
    """
    if not use_nvdec():
        return cpu_filter
    download = "hwdownload,format=nv12"
    return f"{download},{cpu_filter}" if cpu_filter else download


def video_encoder_flags(*, crf: int = 23, preset: str = "veryfast") -> list[str]:
    """Prefer NVENC H.264 encode; CPU libx264 fallback. NVENC accepts CPU or CUDA frames."""
    if use_nvenc():
        cq = max(0, min(51, crf))
        return ["-c:v", "h264_nvenc", "-preset", _NVENC_PRESET_MAP.get(preset, "p4"), "-cq", str(cq)]
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]


def capture_jpeg_frame(stream_url: str, timeout: float = 12.0) -> bytes | None:
    """Grab a single JPEG frame from RTSP or HTTP video via ffmpeg."""
    url = (stream_url or "").strip()
    if not url:
        return None
    exe = ffmpeg_path()
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        *hwaccel_input_flags(),
        *(rtsp_input_extra() if url.lower().startswith("rtsp") else []),
        "-i",
        url,
        "-frames:v",
        "1",
    ]
    vf = gpu_aware_vf(None)
    if vf:
        cmd += ["-vf", vf]
    cmd += [
        "-f",
        "image2",
        "-q:v",
        "2",
        "pipe:1",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout


def _stream_fps() -> int:
    from django.conf import settings

    raw = getattr(settings, "CAMERA_STREAM_FPS", None) or os.getenv("ML_LIVE_STREAM_FPS", "25")
    try:
        return max(1, int(float(raw)))
    except (TypeError, ValueError):
        return 25


def _preview_width_cap() -> int:
    try:
        from django.conf import settings

        return max(320, int(getattr(settings, "CAMERA_PREVIEW_WIDTH_CAP", 1280) or 1280))
    except (TypeError, ValueError):
        return 1280


def _preview_max_width() -> int:
    """Preview scale width. Configured CAMERA_PREVIEW_MAX_WIDTH, never above the cap (0 = cap)."""
    cap = _preview_width_cap()
    raw = None
    try:
        from django.conf import settings

        raw = getattr(settings, "CAMERA_PREVIEW_MAX_WIDTH", None)
    except Exception:
        raw = None
    if raw is None:
        raw = os.getenv("CAMERA_PREVIEW_MAX_WIDTH", "0")
    try:
        width = max(0, int(raw))
    except (TypeError, ValueError):
        width = 0
    if width <= 0 or width > cap:
        return cap
    return width


def _preview_vf() -> str:
    fps = _stream_fps()
    max_w = _preview_max_width()
    if max_w <= 0:
        return f"fps={fps}"
    return f"fps={fps},scale='min(iw,{max_w})':-2:flags=lanczos"


# A stream that produces no video for this long is killed, so the HTTP response ends and
# its slot in ops_central.stream_limits is released. Without this, ffmpeg blocked on a
# dead NVR (network drop) holds the slot forever and users get "429 Too many streams".
MJPEG_STALL_SEC = max(5.0, float(os.getenv("MJPEG_STALL_SEC", "20") or 20))


def _iter_mjpeg_parts(proc: subprocess.Popen) -> Iterator[bytes]:
    """Yield multipart JPEG parts from ffmpeg stdout; kill ffmpeg on stall or close."""
    last_data = [time.monotonic()]
    done = threading.Event()

    def _watchdog() -> None:
        while not done.wait(2.0):
            if time.monotonic() - last_data[0] > MJPEG_STALL_SEC:
                try:
                    proc.kill()  # the blocked read below then returns EOF
                except Exception:
                    pass
                return

    threading.Thread(target=_watchdog, daemon=True, name="mjpeg-stall-watchdog").start()

    buffer = b""
    try:
        while True:
            chunk = proc.stdout.read(4096)
            if not chunk:
                break
            last_data[0] = time.monotonic()
            buffer += chunk
            start = buffer.find(b"\xff\xd8")
            end = buffer.find(b"\xff\xd9")
            if start == -1 or end == -1 or end < start:
                continue
            jpg = buffer[start : end + 2]
            buffer = buffer[end + 2 :]
            yield (
                b"--frame\r\n"
                b"Content-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
            )
    finally:
        done.set()
        proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()


def generate_mjpeg_frames(rtsp_url: str) -> Iterator[bytes]:
    """Yield multipart MJPEG chunks from an NVR main RTSP source via ffmpeg.

    ffmpeg is killed in ``finally`` — closing the generator (client disconnect →
    StreamingHttpResponse.close()) raises GeneratorExit at the yield and ends the process.
    """
    exe = ffmpeg_path()
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        *hwaccel_input_flags(),
        *rtsp_input_extra(),
        "-i",
        rtsp_url,
        "-an",
        "-vf",
        gpu_aware_vf(_preview_vf()),
        "-f",
        "mjpeg",
        "-q:v",
        "3" if _preview_max_width() <= 0 else "8",
        "-",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except FileNotFoundError:
        return
    if not proc.stdout:
        proc.kill()
        return
    yield from _iter_mjpeg_parts(proc)


def generate_view_mjpeg_frames(
    rtsp_url: str,
    *,
    max_width: int = 1920,
    fps: int = 15,
    jpeg_quality: int = 3,
) -> Iterator[bytes]:
    """
    High-quality viewing MJPEG from NVR main RTSP (bypasses ML 720p buffer).
    max_width=0 keeps native resolution (e.g. 4K).
    """
    exe = ffmpeg_path()
    fps = max(5, min(int(fps), 30))
    q = max(2, min(int(jpeg_quality), 12))
    max_w = max(0, int(max_width))
    if max_w <= 0:
        vf_cpu = f"fps={fps}"
    else:
        vf_cpu = f"fps={fps},scale='min(iw,{max_w})':-2:flags=lanczos"
    device = view_decode_device()
    view_flags = hwaccel_input_flags(device) if device is not None else []
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        *view_flags,
        *rtsp_input_extra(),
        "-i",
        rtsp_url,
        "-an",
        "-vf",
        gpu_aware_vf(vf_cpu) if view_flags else vf_cpu,
        "-f",
        "mjpeg",
        "-q:v",
        str(q),
        "-",
    ]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            env=_decode_env(),
        )
    except FileNotFoundError:
        return
    if not proc.stdout:
        proc.kill()
        return
    yield from _iter_mjpeg_parts(proc)


def capture_view_jpeg_frame(
    rtsp_url: str,
    *,
    max_width: int = 1920,
    timeout: float = 12.0,
) -> bytes | None:
    """Single high-quality JPEG from NVR main RTSP (viewing path)."""
    url = (rtsp_url or "").strip()
    if not url:
        return None
    exe = ffmpeg_path()
    max_w = max(0, int(max_width))
    vf_cpu = None if max_w <= 0 else f"scale='min(iw,{max_w})':-2:flags=lanczos"
    cmd = [
        exe,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        *hwaccel_input_flags(),
        "-rtsp_transport",
        "tcp",
        "-fflags",
        "+discardcorrupt",
        "-err_detect",
        "ignore_err",
        "-i",
        url,
        "-frames:v",
        "1",
    ]
    vf = gpu_aware_vf(vf_cpu)
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-f", "image2", "-q:v", "2", "pipe:1"]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    return proc.stdout
