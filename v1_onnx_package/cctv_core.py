"""Multi-Camera CCTV Movement Detection & OSNet-x1.0 ONNX Person Re-ID — Core Runtime (v1.0)."""

from __future__ import annotations



# Cell 1 [framework]: Config Loader, Hardware Compat & Core Data Contracts

import concurrent.futures
import contextlib
import csv
import functools
import gc
import json
import math
import os
import queue
import shutil
import subprocess
import threading
import time
from abc import ABC, abstractmethod
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import urlparse

import cv2
import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
import yaml
from scipy.optimize import linear_sum_assignment

PROJECT_ROOT = Path(__file__).resolve().parent
_PATCH_MARKER = "_cctv_motion_cpu_nms_patched"

COCO_DEFAULT_NAMES: dict[int, str] = {
    0: "person",
    1: "bicycle",
    2: "car",
    3: "motorcycle",
    5: "bus",
    7: "truck",
}

POSE_SKELETON: list[tuple[int, int]] = [
    (0, 1), (0, 2), (1, 3), (2, 4),
    (5, 6), (5, 7), (7, 9), (6, 8), (8, 10),
    (5, 11), (6, 12), (11, 12),
    (11, 13), (13, 15), (12, 14), (14, 16),
]


def detect_is_live_source(source: str | int) -> bool:
    """Return True if source refers to a live RTSP/RTMP/HTTP stream or camera index."""
    if isinstance(source, int):
        return True
    stripped = str(source).strip()
    if stripped.isdigit():
        return True
    parsed = urlparse(stripped)
    return parsed.scheme.lower() in {"rtsp", "rtsps", "rtmp", "http", "https", "udp", "srt"}


def load_yaml_config(path: str | Path) -> dict[str, Any]:
    """Load and validate a project YAML config file."""
    cfg_path = Path(path)
    if not cfg_path.is_absolute():
        cfg_path = PROJECT_ROOT / cfg_path
    with cfg_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    required = {"cameras", "detector", "tracker", "motion", "output", "runtime"}
    missing = sorted(required - set(data.keys()))
    if missing:
        raise ValueError(f"Config {cfg_path} missing required sections: {missing}")
    return data


def install_torchvision_nms_fallback() -> bool:
    """Install an idempotent CPU-fallback shim on torchvision.ops.nms if CUDA NMS is missing."""
    import torchvision

    current_nms = torchvision.ops.nms
    if getattr(current_nms, _PATCH_MARKER, False):
        return True
    if not torch.cuda.is_available():
        return False

    try:
        probe_boxes = torch.tensor([[0.0, 0.0, 10.0, 10.0]], device="cuda:0")
        probe_scores = torch.tensor([0.9], device="cuda:0")
        current_nms(probe_boxes, probe_scores, 0.5)
        return False
    except (NotImplementedError, RuntimeError) as exc:
        msg = str(exc).lower()
        if isinstance(exc, RuntimeError) and "cuda" not in msg and "nms" not in msg:
            raise

    orig_nms = current_nms

    @functools.wraps(orig_nms)
    def _nms_cpu_fallback(
        boxes: torch.Tensor,
        scores: torch.Tensor,
        iou_threshold: float,
    ) -> torch.Tensor:
        if boxes.is_cuda or scores.is_cuda:
            keep = orig_nms(
                boxes.detach().cpu().float(),
                scores.detach().cpu().float(),
                iou_threshold,
            )
            return keep.to(boxes.device)
        return orig_nms(boxes, scores, iou_threshold)

    setattr(_nms_cpu_fallback, _PATCH_MARKER, True)
    torchvision.ops.nms = _nms_cpu_fallback
    return True


def resolve_devices(gpu_ids: Sequence[int], force_cpu: bool = False) -> list[str]:
    """Resolve active compute device strings from CUDA availability and gpu_ids."""
    if force_cpu or not torch.cuda.is_available():
        return ["cpu"]
    count = torch.cuda.device_count()
    if count <= 0:
        return ["cpu"]
    if not gpu_ids:
        return [f"cuda:{i}" for i in range(count)]
    devices: list[str] = []
    for idx in gpu_ids:
        if idx < 0 or idx >= count:
            raise ValueError(f"Invalid gpu_id={idx}; available CUDA devices={count}")
        dev = f"cuda:{idx}"
        if dev not in devices:
            devices.append(dev)
    return devices


def should_use_fp16(device: str, requested_half: bool) -> bool:
    """Select FP16 only on CUDA architectures without TU117 GTX 16xx FP16 overflow."""
    if not requested_half or not device.startswith("cuda") or not torch.cuda.is_available():
        return False
    idx = int(device.split(":")[1]) if ":" in device else 0
    props = torch.cuda.get_device_properties(idx)
    if "GTX 16" in props.name or float(f"{props.major}.{props.minor}") < 8.0:
        return False
    return True


@functools.lru_cache(maxsize=1)
def has_ffmpeg_cuvid() -> bool:
    """Return True if ffmpeg CLI is on PATH and exposes CUVID NVDEC decoders."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return False
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-decoders"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = proc.stdout + "\n" + proc.stderr
        return "h264_cuvid" in out or "hevc_cuvid" in out
    except Exception:
        return False


def open_video_writer(
    path: str | Path,
    fps: float,
    size: tuple[int, int],
) -> tuple[cv2.VideoWriter, Path]:
    """Open cv2.VideoWriter using codec fallback order: mp4v, avc1, XVID (.avi), MJPG (.avi)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"VideoWriter size must be positive, got {size}")
    safe_fps = max(1.0, float(fps))
    candidates = [
        ("mp4v", target.with_suffix(".mp4")),
        ("avc1", target.with_suffix(".mp4")),
        ("XVID", target.with_suffix(".avi")),
        ("MJPG", target.with_suffix(".avi")),
    ]
    for codec, cand_path in candidates:
        writer = cv2.VideoWriter(
            str(cand_path),
            cv2.VideoWriter_fourcc(*codec),
            safe_fps,
            (width, height),
        )
        if writer.isOpened():
            return writer, cand_path
        writer.release()
    raise RuntimeError(f"Failed to open VideoWriter for {target} with mp4v/avc1/XVID/MJPG.")


@dataclass(slots=True)
class FramePacket:
    """Single decoded video frame with deterministic or monotonic stream timestamp."""

    camera_id: str
    frame_idx: int
    timestamp_s: float
    wall_time_iso: str
    frame: np.ndarray
    fps: float
    width: int
    height: int
    is_live: bool


@dataclass(slots=True)
class Detection:
    """Detector output for one human or vehicle instance."""

    bbox: tuple[float, float, float, float]
    conf: float
    class_id: int
    label: str
    category: str  # "human" | "vehicle"
    keypoints_xy: Optional[np.ndarray] = None  # shape (17, 2)
    keypoints_conf: Optional[np.ndarray] = None  # shape (17,)


@dataclass(slots=True)
class TrackedObject:
    """Active confirmed object track emitted by CameraTracker."""

    track_id: int
    category: str
    class_id: int
    label: str
    bbox: tuple[float, float, float, float]
    conf: float
    hits: int
    age: int
    time_since_update: int
    keypoints_xy: Optional[np.ndarray] = None
    keypoints_conf: Optional[np.ndarray] = None
    prev_camera_id: Optional[str] = None
    camera_handoff: Optional[str] = None


@dataclass(slots=True)
class TrackMotionResult:
    """Per-track movement state, localization coordinates, and trajectory."""

    track_id: int
    category: str
    label: str
    conf: float
    state: str  # "MOVING" | "STATIONARY"
    motion_trigger: Optional[str]  # "displacement" | "pose_vector" | None
    just_started_moving: bool
    just_stopped_moving: bool
    bbox_px: tuple[float, float, float, float]
    bbox_norm: tuple[float, float, float, float]
    position_px: tuple[float, float]
    position_norm: tuple[float, float]
    region: str
    velocity_px_s: tuple[float, float]
    speed_px_s: float
    speed_norm_s: float
    pose_disp_norm: float
    direction_deg: Optional[float]
    direction_cardinal: Optional[str]
    trajectory_px: list[tuple[float, float]]
    net_disp_px: float
    net_disp_norm: float
    keypoints_xy: Optional[np.ndarray] = None
    keypoints_conf: Optional[np.ndarray] = None
    prev_camera_id: Optional[str] = None
    camera_handoff: Optional[str] = None


# Cell 2 [framework]: Resilient Live RTSP & NVDEC Stream Ingestion (StreamReader)
class StreamReader:
    """Threaded live RTSP / deterministic video-file reader with NVDEC -> OpenCV fallback."""

    def __init__(
        self,
        camera_id: str,
        source: str | int,
        is_live: Optional[bool] = None,
        decoder: str = "auto",
        analysis_fps: float = 6.0,
        gpu_idx: int = 0,
        reconnect_delay_s: float = 2.0,
        max_reconnect_delay_s: float = 30.0,
        open_timeout_ms: int = 8000,
        read_timeout_ms: int = 10000,
        clip_fps: float = 10.0,
        max_frame_width: int = 1280,
        on_raw_frame: Optional[Callable[[FramePacket], None]] = None,
    ) -> None:
        if decoder not in {"auto", "opencv", "ffmpeg_nvdec"}:
            raise ValueError(f"Unsupported decoder {decoder!r}")
        if analysis_fps <= 0:
            raise ValueError(f"analysis_fps must be > 0, got {analysis_fps}")

        self.camera_id = camera_id
        self.raw_source = source
        self.source: str | int = (
            int(source) if str(source).strip().isdigit() else self._sanitize_rtsp_url(str(source).strip())
        )
        self.is_live = detect_is_live_source(self.source) if is_live is None else bool(is_live)
        self.requested_decoder = decoder
        self.analysis_fps = float(analysis_fps)
        self.gpu_idx = int(gpu_idx)
        self.reconnect_delay_s = float(reconnect_delay_s)
        self.max_reconnect_delay_s = float(max_reconnect_delay_s)
        self.open_timeout_ms = int(open_timeout_ms)
        self.read_timeout_ms = int(read_timeout_ms)
        self.clip_fps = float(clip_fps)
        self.max_frame_width = int(max_frame_width)
        self.on_raw_frame = on_raw_frame

        self.active_backend = "uninitialized"
        self.fallback_triggered = False
        self.fallback_reason: Optional[str] = None

        self._lock = threading.Lock()
        self._frame_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        self._cap: Optional[cv2.VideoCapture] = None
        self._ffmpeg_proc: Optional[subprocess.Popen] = None
        self._nvdec_meta: Optional[tuple[int, int, float, str]] = None

        self._latest_packet: Optional[FramePacket] = None
        self._latest_seq = 0
        self._last_consumed_seq = 0
        self._last_analysis_mono = 0.0
        self._last_clip_emit_mono = 0.0
        self._live_start_mono = 0.0

        self._file_fps = 25.0
        self._file_size = (0, 0)
        self._file_frame_idx = 0
        self._analysis_stride = 1
        self._clip_stride = 1
        self._eof = False

        self.frames_captured = 0
        self.frames_returned = 0
        self.frames_dropped = 0
        self.reconnect_count = 0
        self.last_error: Optional[str] = None

    @staticmethod
    def _sanitize_rtsp_url(source: int | str) -> int | str:
        """Percent-encode unescaped '@' characters inside RTSP credentials so OpenCV/FFmpeg never misparses passwords."""
        if not isinstance(source, str):
            return source
        stripped = source.strip()
        lower = stripped.lower()
        if not (lower.startswith("rtsp://") or lower.startswith("rtsps://") or lower.startswith("rtmp://")):
            return stripped
        scheme_end = stripped.find("://") + 3
        rest = stripped[scheme_end:]
        slash_idx = rest.find("/")
        authority = rest if slash_idx < 0 else rest[:slash_idx]
        path_part = "" if slash_idx < 0 else rest[slash_idx:]
        if authority.count("@") > 1:
            userinfo, hostpart = authority.rsplit("@", 1)
            userinfo = userinfo.replace("@", "%40")
            return f"{stripped[:scheme_end]}{userinfo}@{hostpart}{path_part}"
        return stripped

    def _resolve_file_path(self) -> str | int:
        if isinstance(self.source, int) or detect_is_live_source(self.source):
            return self.source
        p = Path(str(self.source))
        if not p.is_absolute():
            p = PROJECT_ROOT / p
        return str(p)

    def _configure_opencv_rtsp_env(self) -> None:
        timeout_us = max(500_000, self.open_timeout_ms * 1000)
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
            f"rtsp_transport;tcp|stimeout;{timeout_us}|rw_timeout;{timeout_us}|max_delay;500000"
        )

    def _probe_nvdec_stream(self, src: str) -> Optional[tuple[int, int, float, str]]:
        ffprobe_bin = shutil.which("ffprobe")
        if not ffprobe_bin or not has_ffmpeg_cuvid():
            return None
        try:
            proc = subprocess.run(
                [
                    ffprobe_bin,
                    "-v",
                    "error",
                    "-rtsp_transport",
                    "tcp",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=width,height,r_frame_rate,codec_name",
                    "-of",
                    "json",
                    src,
                ],
                capture_output=True,
                text=True,
                timeout=max(0.5, self.open_timeout_ms / 1000.0),
                check=False,
            )
            if proc.returncode != 0:
                return None
            streams = json.loads(proc.stdout or "{}").get("streams", [])
            if not streams:
                return None
            st = streams[0]
            w = int(st.get("width", 0))
            h = int(st.get("height", 0))
            if w <= 0 or h <= 0:
                return None
            rate_str = str(st.get("r_frame_rate", "25/1"))
            if "/" in rate_str:
                num, den = rate_str.split("/", 1)
                fps = float(num) / max(1.0, float(den))
            else:
                fps = float(rate_str)
            codec = str(st.get("codec_name", "h264")).lower()
            cuvid_map = {
                "hevc": "hevc_cuvid",
                "h265": "hevc_cuvid",
                "mpeg4": "mpeg4_cuvid",
                "av1": "av1_cuvid",
                "vp9": "vp9_cuvid",
                "vp8": "vp8_cuvid",
                "mjpeg": "mjpeg_cuvid",
                "h264": "h264_cuvid",
            }
            cuvid = next((v for k, v in cuvid_map.items() if k in codec), "h264_cuvid")
            return (w, h, fps if fps > 0 else 25.0, cuvid)
        except Exception:
            return None

    def _open_nvdec(self) -> bool:
        src = str(self._resolve_file_path())
        meta = self._probe_nvdec_stream(src)
        if meta is None:
            self.fallback_triggered = True
            self.fallback_reason = "FFmpeg CUVID/ffprobe unavailable or stream probe failed"
            return False

        w, h, fps, cuvid = meta
        ffmpeg_bin = shutil.which("ffmpeg")
        if not ffmpeg_bin:
            self.fallback_triggered = True
            self.fallback_reason = "ffmpeg binary not found"
            return False

        out_w, out_h = w, h
        if self.max_frame_width > 0 and w > self.max_frame_width:
            out_w = int(self.max_frame_width)
            out_h = max(2, int(round(h * (out_w / float(w)))) // 2 * 2)

        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-hwaccel",
            "cuda",
            "-hwaccel_device",
            str(self.gpu_idx),
            "-c:v",
            cuvid,
        ]
        if self.is_live:
            cmd.extend(["-rtsp_transport", "tcp", "-fflags", "nobuffer", "-flags", "low_delay"])
        cmd.extend(["-i", src])
        vf_parts: list[str] = []
        if self.is_live:
            # Cap decoded output rate before RGB conversion/pipe I/O (12 FPS covers 10 FPS clips + smooth display + AI with 2x less CPU)
            nvdec_out_fps = max(10, min(15, int(math.ceil(max(self.clip_fps, self.analysis_fps) + 2.0))))
            if fps > nvdec_out_fps + 1.0:
                vf_parts.append(f"fps={nvdec_out_fps}")
        if (out_w, out_h) != (w, h):
            vf_parts.append(f"scale={out_w}:{out_h}")
        if vf_parts:
            cmd.extend(["-vf", ",".join(vf_parts)])
        cmd.extend(["-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1"])
        try:
            self._ffmpeg_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=out_w * out_h * 3 * 2,
            )
            self._nvdec_meta = (out_w, out_h, fps, cuvid)
            self._file_fps = fps if 1.0 <= fps <= 240.0 else 25.0
            self._file_size = (out_w, out_h)
            self._analysis_stride = max(1, int(round(self._file_fps / self.analysis_fps)))
            self._clip_stride = max(1, int(round(self._file_fps / max(1.0, self.clip_fps))))
            self.active_backend = "ffmpeg_nvdec"
            return True
        except Exception as exc:
            self.fallback_triggered = True
            self.fallback_reason = f"NVDEC spawn error: {exc}"
            self._ffmpeg_proc = None
            return False

    def _open_opencv(self) -> bool:
        src = self._resolve_file_path()
        if isinstance(src, str) and not detect_is_live_source(src) and not Path(src).is_file():
            self.last_error = f"Video file not found: {src}"
            return False

        if self.is_live:
            self._configure_opencv_rtsp_env()

        cap: Optional[cv2.VideoCapture] = None
        if isinstance(src, int):
            cap = cv2.VideoCapture(src)
        else:
            params = [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC,
                self.open_timeout_ms,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC,
                self.read_timeout_ms,
            ]
            try:
                cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG, params)
            except Exception:
                cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)

        if cap is None or not cap.isOpened():
            if cap is not None:
                cap.release()
            self.last_error = f"OpenCV failed to open {src}"
            return False

        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self._cap = cap
        self.active_backend = "opencv"
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        self._file_fps = fps if 1.0 <= fps <= 240.0 else 25.0
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        self._file_size = (w, h)
        self._analysis_stride = max(1, int(round(self._file_fps / self.analysis_fps)))
        self._clip_stride = max(1, int(round(self._file_fps / max(1.0, self.clip_fps))))
        return True

    def _open_backend(self) -> bool:
        # Use dedicated hardware NVDEC ASIC on CUDA GPUs (>=3.5 GB) so 4-50 RTSP streams don't peg CPU at 85%!
        has_nvdec_vram = False
        if torch.cuda.is_available():
            try:
                has_nvdec_vram = torch.cuda.get_device_properties(self.gpu_idx).total_memory >= int(3.5 * (1024**3))
            except Exception:
                has_nvdec_vram = False
        wants_nvdec = (
            self.requested_decoder == "ffmpeg_nvdec"
            or (self.requested_decoder == "auto" and self.is_live and has_ffmpeg_cuvid() and has_nvdec_vram)
        )
        if wants_nvdec and not self.fallback_triggered:
            if self._open_nvdec():
                return True
        elif self.requested_decoder == "ffmpeg_nvdec" and not has_ffmpeg_cuvid():
            self.fallback_triggered = True
            self.fallback_reason = "Requested ffmpeg_nvdec but CUVID/ffmpeg is unavailable; using opencv"
        return self._open_opencv()

    def _close_backend(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None
        if self._ffmpeg_proc is not None:
            try:
                self._ffmpeg_proc.terminate()
                self._ffmpeg_proc.wait(timeout=2)
            except Exception:
                self._ffmpeg_proc.kill()
            self._ffmpeg_proc = None

    def _read_single_frame(self) -> tuple[bool, Optional[np.ndarray]]:
        if self.active_backend == "ffmpeg_nvdec" and self._ffmpeg_proc is not None and self._nvdec_meta is not None:
            w, h, _, _ = self._nvdec_meta
            expected = w * h * 3
            assert self._ffmpeg_proc.stdout is not None
            raw = self._ffmpeg_proc.stdout.read(expected)
            if len(raw) != expected:
                return False, None
            frame = np.frombuffer(raw, dtype=np.uint8).reshape((h, w, 3)).copy()
            return True, frame

        if self._cap is not None:
            return self._cap.read()
        return False, None

    def _live_capture_loop(self) -> None:
        backoff = self.reconnect_delay_s
        while not self._stop_event.is_set():
            if self._cap is None and self._ffmpeg_proc is None:
                if not self._open_backend():
                    self.reconnect_count += 1
                    self._stop_event.wait(backoff)
                    backoff = min(self.max_reconnect_delay_s, backoff * 2.0)
                    continue
                backoff = self.reconnect_delay_s

            ok, frame = self._read_single_frame()
            if not ok or frame is None:
                if self.active_backend == "ffmpeg_nvdec" and self.frames_captured == 0 and self.requested_decoder == "auto":
                    self.fallback_triggered = True
                    self.fallback_reason = "NVDEC produced 0 frames (session/codec limit); falling back to OpenCV"
                self.last_error = "Stream read returned EOF/error; reconnecting"
                self._close_backend()
                self.reconnect_count += 1
                self._stop_event.wait(backoff)
                backoff = min(self.max_reconnect_delay_s, backoff * 2.0)
                continue

            backoff = self.reconnect_delay_s
            if self.max_frame_width > 0 and frame.shape[1] > self.max_frame_width:
                _scale = self.max_frame_width / float(frame.shape[1])
                _new_h = max(2, int(round(frame.shape[0] * _scale)) // 2 * 2)
                frame = cv2.resize(frame, (self.max_frame_width, _new_h), interpolation=cv2.INTER_LINEAR)
            now_mono = time.monotonic()
            h, w = frame.shape[:2]
            fps = self._nvdec_meta[2] if self._nvdec_meta else self._file_fps
            pkt = FramePacket(
                camera_id=self.camera_id,
                frame_idx=self.frames_captured,
                timestamp_s=round(now_mono - self._live_start_mono, 4),
                wall_time_iso=datetime.now(timezone.utc).isoformat(),
                frame=frame,
                fps=fps,
                width=w,
                height=h,
                is_live=True,
            )
            self.frames_captured += 1

            with self._lock:
                if self._latest_seq > self._last_consumed_seq:
                    self.frames_dropped += 1
                self._latest_packet = pkt
                self._latest_seq += 1
                self._frame_event.set()

            if self.on_raw_frame is not None and (now_mono - self._last_clip_emit_mono) >= (1.0 / max(1.0, self.clip_fps)):
                self._last_clip_emit_mono = now_mono
                self.on_raw_frame(pkt)

        self._close_backend()

    def start(self, shared_start_mono: Optional[float] = None) -> "StreamReader":
        """Start stream ingestion (background thread for live, synchronous open for files)."""
        self._stop_event.clear()
        self._eof = False
        self._live_start_mono = time.monotonic() if shared_start_mono is None else float(shared_start_mono)

        if self.is_live:
            self._thread = threading.Thread(
                target=self._live_capture_loop,
                name=f"StreamReader-{self.camera_id}",
                daemon=True,
            )
            self._thread.start()
        else:
            if not self._open_backend():
                raise RuntimeError(f"Failed to open video file {self.source}: {self.last_error}")
        return self

    def peek_latest_packet(self) -> Optional[FramePacket]:
        """Return the most recent decoded live packet without advancing the analysis consumer cursor."""
        with self._lock:
            return self._latest_packet

    def read_for_analysis(self, timeout_s: float = 0.05) -> Optional[FramePacket]:
        """Return the next frame ready for detector inference paced by analysis_fps."""
        if self.is_live:
            now_mono = time.monotonic()
            min_interval = 1.0 / self.analysis_fps
            if self._last_analysis_mono > 0 and (now_mono - self._last_analysis_mono) < min_interval:
                return None

            with self._lock:
                has_new = self._latest_seq > self._last_consumed_seq
            if not has_new:
                if timeout_s <= 0 or not self._frame_event.wait(timeout=timeout_s):
                    return None

            with self._lock:
                if self._latest_seq <= self._last_consumed_seq or self._latest_packet is None:
                    self._frame_event.clear()
                    return None
                pkt = self._latest_packet
                self._last_consumed_seq = self._latest_seq
                self._frame_event.clear()

            self._last_analysis_mono = time.monotonic()
            self.frames_returned += 1
            return pkt

        # Deterministic offline video-file ingestion: read sequentially until an analysis stride hits
        while not self._eof and not self._stop_event.is_set():
            ok, frame = self._read_single_frame()
            if not ok or frame is None:
                self._eof = True
                self._close_backend()
                return None

            fidx = self._file_frame_idx
            self._file_frame_idx += 1
            self.frames_captured += 1
            h, w = frame.shape[:2]
            pkt = FramePacket(
                camera_id=self.camera_id,
                frame_idx=fidx,
                timestamp_s=round(fidx / self._file_fps, 4),
                wall_time_iso=datetime.now(timezone.utc).isoformat(),
                frame=frame,
                fps=self._file_fps,
                width=w,
                height=h,
                is_live=False,
            )
            if self.on_raw_frame is not None and (fidx % self._clip_stride == 0):
                self.on_raw_frame(pkt)

            if fidx % self._analysis_stride == 0:
                self.frames_returned += 1
                return pkt
        return None

    @property
    def is_eof(self) -> bool:
        return self._eof

    def stats(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "is_live": self.is_live,
            "requested_decoder": self.requested_decoder,
            "active_backend": self.active_backend,
            "fallback_triggered": self.fallback_triggered,
            "fallback_reason": self.fallback_reason,
            "frames_captured": self.frames_captured,
            "frames_returned": self.frames_returned,
            "frames_dropped": self.frames_dropped,
            "reconnect_count": self.reconnect_count,
            "eof": self._eof,
            "last_error": self.last_error,
        }

    def stop(self) -> None:
        """Signal stop and clean up background capture thread / decoders."""
        self._stop_event.set()
        self._frame_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._close_backend()


# Cell 3 [framework]: Dual-Model Batched Detector (BaseDetector & DualYoloBatchDetector)
class BaseDetector(ABC):
    """Abstract batched detector interface supporting live YOLO models and deterministic mocks."""

    @abstractmethod
    def predict_batch(self, frames: Sequence[np.ndarray]) -> list[list[Detection]]:
        """Run human + vehicle detection over a batch of BGR frames."""

    def warmup(self) -> None:
        """Optionally warm up model weights/CUDA kernels."""


class DualYoloBatchDetector(BaseDetector):
    """Batched dual detector: yolo26x-pose (humans + 17 kpts) + yolo26x (vehicles)."""

    def __init__(
        self,
        detector_cfg: dict[str, Any],
        device: str = "cuda:0",
        sequential_models: bool = False,
    ) -> None:
        self.cfg = detector_cfg
        self.device = device
        self.sequential_models = bool(sequential_models or detector_cfg.get("sequential_models", False))
        self.human_classes = [int(c) for c in detector_cfg.get("human_classes", [0])]
        self.vehicle_classes = [int(c) for c in detector_cfg.get("vehicle_classes", [1, 2, 3, 5, 7])]
        self.human_set = set(self.human_classes)
        self.vehicle_set = set(self.vehicle_classes)
        self.imgsz = int(detector_cfg.get("imgsz", 640))
        self.batch_size = int(detector_cfg.get("batch_size", 4))
        self.pad_to_batch_size = bool(detector_cfg.get("pad_to_batch_size", False))
        self.iou_nms = float(detector_cfg.get("iou_nms", 0.50))

        self.human_conf = float(detector_cfg.get("human_conf", 0.30))
        self.vehicle_conf = float(detector_cfg.get("vehicle_conf", 0.35))
        self.track_low_conf = float(detector_cfg.get("track_low_conf", 0.15))

        if device.startswith("cuda"):
            install_torchvision_nms_fallback()

        dev_idx = int(device.split(":")[1]) if ":" in device else 0
        self._low_vram_gpu = bool(
            device.startswith("cuda")
            and torch.cuda.is_available()
            and torch.cuda.get_device_properties(dev_idx).total_memory < 6 * (1024**3)
        )
        self.use_half = should_use_fp16(device, bool(detector_cfg.get("half", True)))
        if str(detector_cfg.get("model_path", "")).lower().endswith(".onnx"):
            self.use_half = False

        det_path = Path(str(detector_cfg["model_path"]))
        if not det_path.is_absolute():
            det_path = PROJECT_ROOT / det_path
        self._det_path = det_path

        self.use_pose = bool(detector_cfg.get("use_pose", False) and detector_cfg.get("pose_model_path"))
        self._pose_path: Optional[Path] = None
        if self.use_pose:
            pose_path = Path(str(detector_cfg["pose_model_path"]))
            if not pose_path.is_absolute():
                pose_path = PROJECT_ROOT / pose_path
            self._pose_path = pose_path

        # Always keep yolo26x.pt loaded/active for strong human & vehicle detection; detect_vehicles only toggles vehicle classes.
        self.detect_vehicles = bool(detector_cfg.get("detect_vehicles", True))
        self.pose_every_n_frames = max(1, int(detector_cfg.get("pose_every_n_frames", 1)))
        self._batch_counter = 0

        self.vehicle_model = None
        self.pose_model = None
        self.names = dict(COCO_DEFAULT_NAMES)

        if not self.sequential_models:
            from ultralytics import YOLO

            self.vehicle_model = YOLO(str(self._det_path), task="detect")
            if self.use_pose and self._pose_path is not None:
                self.pose_model = YOLO(str(self._pose_path), task="pose")

            raw_names = getattr(self.vehicle_model, "names", None)
            if isinstance(raw_names, dict):
                self.names = {int(k): str(v) for k, v in raw_names.items()}
            elif isinstance(raw_names, (list, tuple)):
                self.names = {idx: str(name) for idx, name in enumerate(raw_names)}

    def _build_kwargs(self, conf: float, classes: list[int]) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "imgsz": self.imgsz,
            "conf": conf,
            "iou": self.iou_nms,
            "classes": classes,
            "device": self.device,
            "verbose": False,
        }
        if self.use_half:
            kw["half"] = True
        return kw

    def warmup(self) -> None:
        if self.sequential_models:
            return
        if self.device.startswith("cuda"):
            torch.cuda.empty_cache()
        dummy = np.zeros((max(64, self.imgsz), max(64, self.imgsz), 3), dtype=np.uint8)
        target_classes = sorted(self.human_set | self.vehicle_set) if self.detect_vehicles else list(self.human_classes)
        det_warm_conf = (
            min(self.track_low_conf, self.human_conf, self.vehicle_conf)
            if self.detect_vehicles
            else min(self.track_low_conf, self.human_conf)
        )
        if self.vehicle_model is not None:
            _ = self.vehicle_model.predict(
                source=[dummy],
                **self._build_kwargs(det_warm_conf, target_classes),
            )
            if self.device.startswith("cuda"):
                torch.cuda.empty_cache()
        if self.use_pose and self.pose_model is not None:
            _ = self.pose_model.predict(
                source=[dummy],
                **self._build_kwargs(min(self.track_low_conf, self.human_conf), self.human_classes),
            )
            if self.device.startswith("cuda"):
                torch.cuda.empty_cache()

    def close(self) -> None:
        """Release loaded models and clear CUDA/host memory."""
        self.vehicle_model = None
        self.pose_model = None
        gc.collect()
        if self.device.startswith("cuda") and torch.cuda.is_available():
            torch.cuda.empty_cache()

    def _extract_det_boxes(self, res: Any, allowed_classes: set[int], category: str) -> list[Detection]:
        out: list[Detection] = []
        boxes = res.boxes
        if boxes is None or len(boxes) == 0:
            return out
        xyxy_arr = boxes.xyxy.detach().cpu().numpy()
        conf_arr = boxes.conf.detach().cpu().numpy()
        cls_arr = boxes.cls.detach().cpu().numpy().astype(int)
        for xyxy, conf_val, cls_id in zip(xyxy_arr, conf_arr, cls_arr):
            cid = int(cls_id)
            if cid not in allowed_classes or not np.isfinite(xyxy).all():
                continue
            x1, y1, x2, y2 = (float(xyxy[0]), float(xyxy[1]), float(xyxy[2]), float(xyxy[3]))
            if x2 <= x1 or y2 <= y1:
                continue
            label = self.names.get(cid, COCO_DEFAULT_NAMES.get(cid, str(cid)))
            out.append(Detection((x1, y1, x2, y2), float(conf_val), cid, label, category))
        return out

    def _extract_pose_humans(self, res: Any) -> list[Detection]:
        out: list[Detection] = []
        boxes = res.boxes
        if boxes is None or len(boxes) == 0:
            return out
        xyxy_arr = boxes.xyxy.detach().cpu().numpy()
        conf_arr = boxes.conf.detach().cpu().numpy()
        kpts = res.keypoints
        kpts_xy = kpts.xy.detach().cpu().numpy() if kpts is not None else None
        kpts_conf = (
            kpts.conf.detach().cpu().numpy()
            if (kpts is not None and kpts.conf is not None)
            else None
        )
        for i, (xyxy, conf_val) in enumerate(zip(xyxy_arr, conf_arr)):
            if not np.isfinite(xyxy).all():
                continue
            x1, y1, x2, y2 = (float(xyxy[0]), float(xyxy[1]), float(xyxy[2]), float(xyxy[3]))
            if x2 <= x1 or y2 <= y1:
                continue
            k_xy = None
            k_c = None
            if kpts_xy is not None and i < len(kpts_xy) and np.isfinite(kpts_xy[i]).all():
                k_xy = kpts_xy[i].astype(np.float32)
                if kpts_conf is not None and i < len(kpts_conf):
                    k_c = kpts_conf[i].astype(np.float32)
                else:
                    k_c = np.ones((k_xy.shape[0],), dtype=np.float32)
            out.append(Detection((x1, y1, x2, y2), float(conf_val), 0, "person", "human", k_xy, k_c))
        return out

    @staticmethod
    def _fuse_human_detections(
        det_humans: list[Detection],
        pose_humans: list[Detection],
        human_conf: float,
        iou_thresh: float = 0.30,
    ) -> list[Detection]:
        if not pose_humans:
            return list(det_humans)
        if not det_humans:
            return [p for p in pose_humans if p.conf >= human_conf]
        d_arr = np.array([d.bbox for d in det_humans], dtype=np.float32)
        p_arr = np.array([p.bbox for p in pose_humans], dtype=np.float32)
        ix1 = np.maximum(p_arr[:, None, 0], d_arr[None, :, 0])
        iy1 = np.maximum(p_arr[:, None, 1], d_arr[None, :, 1])
        ix2 = np.minimum(p_arr[:, None, 2], d_arr[None, :, 2])
        iy2 = np.minimum(p_arr[:, None, 3], d_arr[None, :, 3])
        inter = np.maximum(0.0, ix2 - ix1) * np.maximum(0.0, iy2 - iy1)
        p_area = np.maximum(1.0, (p_arr[:, 2] - p_arr[:, 0]) * (p_arr[:, 3] - p_arr[:, 1]))
        d_area = np.maximum(1.0, (d_arr[:, 2] - d_arr[:, 0]) * (d_arr[:, 3] - d_arr[:, 1]))
        iou_mat = inter / np.maximum(1.0, p_area[:, None] + d_area[None, :] - inter)

        matched_det_to_pose: dict[int, int] = {}
        matched_poses: set[int] = set()
        pairs = [
            (float(iou_mat[pi, di]), pi, di)
            for pi in range(len(pose_humans))
            for di in range(len(det_humans))
            if float(iou_mat[pi, di]) >= iou_thresh
        ]
        pairs.sort(key=lambda t: t[0], reverse=True)
        for _, pi, di in pairs:
            if pi in matched_poses or di in matched_det_to_pose:
                continue
            matched_poses.add(pi)
            matched_det_to_pose[di] = pi

        fused: list[Detection] = []
        for di, det in enumerate(det_humans):
            pi = matched_det_to_pose.get(di)
            if pi is not None:
                pose = pose_humans[pi]
                fused.append(
                    Detection(
                        bbox=det.bbox,
                        conf=max(det.conf, pose.conf),
                        class_id=det.class_id,
                        label=det.label,
                        category=det.category,
                        keypoints_xy=pose.keypoints_xy,
                        keypoints_conf=pose.keypoints_conf,
                    )
                )
            else:
                fused.append(det)
        for pi, pose in enumerate(pose_humans):
            if pi not in matched_poses and pose.conf >= human_conf and float(iou_mat[pi].max()) < iou_thresh:
                fused.append(pose)
        return fused

    def predict_batch(self, frames: Sequence[np.ndarray]) -> list[list[Detection]]:
        if not frames:
            return []
        real_count = len(frames)
        batch_input = list(frames)
        if self.pad_to_batch_size and real_count < self.batch_size:
            pad_frame = np.zeros_like(batch_input[0])
            batch_input.extend([pad_frame] * (self.batch_size - real_count))

        run_pose_now = bool(self.use_pose and (self._batch_counter % self.pose_every_n_frames == 0))
        self._batch_counter += 1
        target_classes = sorted(self.human_set | self.vehicle_set) if self.detect_vehicles else list(self.human_classes)
        min_conf = (
            min(self.track_low_conf, self.human_conf, self.vehicle_conf)
            if self.detect_vehicles
            else min(self.track_low_conf, self.human_conf)
        )
        hum_conf = min(self.track_low_conf, self.human_conf)

        if self.sequential_models:
            from ultralytics import YOLO

            v_model = YOLO(str(self._det_path), task="detect")
            det_res = v_model.predict(source=batch_input, **self._build_kwargs(min_conf, target_classes))[:real_count]
            det_humans_b = [self._extract_det_boxes(dr, self.human_set, "human") for dr in det_res]
            det_vehs_b = (
                [self._extract_det_boxes(dr, self.vehicle_set, "vehicle") for dr in det_res]
                if self.detect_vehicles
                else [[] for _ in range(real_count)]
            )
            if self.device.startswith("cuda"):
                torch.cuda.synchronize()
            del v_model, det_res
            gc.collect()
            if self.device.startswith("cuda"):
                torch.cuda.empty_cache()

            if run_pose_now and self._pose_path is not None:
                p_model = YOLO(str(self._pose_path), task="pose")
                pose_res = p_model.predict(source=batch_input, **self._build_kwargs(hum_conf, self.human_classes))[:real_count]
                pose_humans_b = [self._extract_pose_humans(pr) for pr in pose_res]
                if self.device.startswith("cuda"):
                    torch.cuda.synchronize()
                del p_model, pose_res
                gc.collect()
                if self.device.startswith("cuda"):
                    torch.cuda.empty_cache()
                return [
                    self._fuse_human_detections(dh, ph, self.human_conf) + dv
                    for dh, ph, dv in zip(det_humans_b, pose_humans_b, det_vehs_b)
                ]
            return [dh + dv for dh, dv in zip(det_humans_b, det_vehs_b)]

        assert self.vehicle_model is not None
        det_res = self.vehicle_model.predict(
            source=batch_input,
            **self._build_kwargs(min_conf, target_classes),
        )[:real_count]
        det_humans_b = [self._extract_det_boxes(dr, self.human_set, "human") for dr in det_res]
        det_vehs_b = (
            [self._extract_det_boxes(dr, self.vehicle_set, "vehicle") for dr in det_res]
            if self.detect_vehicles
            else [[] for _ in range(real_count)]
        )
        if run_pose_now and self.pose_model is not None:
            pose_res = self.pose_model.predict(
                source=batch_input,
                **self._build_kwargs(hum_conf, self.human_classes),
            )[:real_count]
            pose_humans_b = [self._extract_pose_humans(pr) for pr in pose_res]
            return [
                self._fuse_human_detections(dh, ph, self.human_conf) + dv
                for dh, ph, dv in zip(det_humans_b, pose_humans_b, det_vehs_b)
            ]
        return [dh + dv for dh, dv in zip(det_humans_b, det_vehs_b)]


# Cell 4 [framework]: Per-Camera Kalman + Two-Stage ByteTrack Tracker (Zero lap)
def _bbox_iou_matrix(boxes_a: np.ndarray, boxes_b: np.ndarray) -> np.ndarray:
    """Compute pairwise IoU matrix between (N, 4) and (M, 4) xyxy arrays."""
    if len(boxes_a) == 0 or len(boxes_b) == 0:
        return np.zeros((len(boxes_a), len(boxes_b)), dtype=np.float32)
    x1 = np.maximum(boxes_a[:, None, 0], boxes_b[None, :, 0])
    y1 = np.maximum(boxes_a[:, None, 1], boxes_b[None, :, 1])
    x2 = np.minimum(boxes_a[:, None, 2], boxes_b[None, :, 2])
    y2 = np.minimum(boxes_a[:, None, 3], boxes_b[None, :, 3])
    inter = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    area_a = np.maximum(1.0, (boxes_a[:, 2] - boxes_a[:, 0]) * (boxes_a[:, 3] - boxes_a[:, 1]))
    area_b = np.maximum(1.0, (boxes_b[:, 2] - boxes_b[:, 0]) * (boxes_b[:, 3] - boxes_b[:, 1]))
    union = np.maximum(1.0, area_a[:, None] + area_b[None, :] - inter)
    return inter / union


class KalmanBoxFilter:
    """dt-aware constant-velocity Kalman filter over [cx, cy, w, h, vx, vy, vw, vh]."""

    def __init__(self, bbox: tuple[float, float, float, float]) -> None:
        x1, y1, x2, y2 = bbox
        w = max(2.0, x2 - x1)
        h = max(2.0, y2 - y1)
        cx = x1 + 0.5 * w
        cy = y1 + 0.5 * h
        self.x = np.array([cx, cy, w, h, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
        self.P = np.diag([10.0, 10.0, 10.0, 10.0, 400.0, 400.0, 100.0, 100.0])
        self.H = np.zeros((4, 8), dtype=np.float64)
        self.H[0, 0] = self.H[1, 1] = self.H[2, 2] = self.H[3, 3] = 1.0
        self.R = np.diag([4.0, 4.0, 9.0, 9.0])

    def predict(self, dt: float) -> tuple[float, float, float, float]:
        F = np.eye(8, dtype=np.float64)
        F[0, 4] = F[1, 5] = F[2, 6] = F[3, 7] = dt
        pos_q = max(1.0, 25.0 * dt)
        vel_q = max(4.0, 160.0 * dt)
        Q = np.diag([pos_q, pos_q, pos_q * 0.5, pos_q * 0.5, vel_q, vel_q, vel_q * 0.25, vel_q * 0.25])
        self.x = F @ self.x
        self.x[2] = max(2.0, self.x[2])
        self.x[3] = max(2.0, self.x[3])
        self.P = F @ self.P @ F.T + Q
        return self.bbox

    def update(self, bbox: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
        x1, y1, x2, y2 = bbox
        w = max(2.0, x2 - x1)
        h = max(2.0, y2 - y1)
        z = np.array([x1 + 0.5 * w, y1 + 0.5 * h, w, h], dtype=np.float64)
        y = z - self.H @ self.x
        S = self.H @ self.P @ self.H.T + self.R
        K = self.P @ self.H.T @ np.linalg.inv(S)
        self.x = self.x + K @ y
        self.x[2] = max(2.0, self.x[2])
        self.x[3] = max(2.0, self.x[3])
        I = np.eye(8, dtype=np.float64)
        self.P = (I - K @ self.H) @ self.P
        max_v = 4.0 * max(20.0, self.x[2], self.x[3])
        self.x[4] = float(np.clip(self.x[4], -max_v, max_v))
        self.x[5] = float(np.clip(self.x[5], -max_v, max_v))
        return self.bbox

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        cx, cy, w, h = self.x[:4]
        return (float(cx - 0.5 * w), float(cy - 0.5 * h), float(cx + 0.5 * w), float(cy + 0.5 * h))


class _OSConvLayer(nn.Module):
    def __init__(self, in_c: int, out_c: int, k: int, s: int = 1, p: int = 0) -> None:
        super().__init__()
        self.conv = nn.Conv2d(in_c, out_c, k, stride=s, padding=p, bias=False)
        self.bn = nn.BatchNorm2d(out_c)
        self.relu = nn.ReLU(inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.relu(self.bn(self.conv(x)))


class _OSConv1x1(nn.Module):
    def __init__(self, in_c: int, out_c: int) -> None:
        super().__init__()
        self.conv = nn.Conv2d(in_c, out_c, 1, stride=1, padding=0, bias=False)
        self.bn = nn.BatchNorm2d(out_c)
        self.relu = nn.ReLU(inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.relu(self.bn(self.conv(x)))


class _OSConv1x1Linear(nn.Module):
    def __init__(self, in_c: int, out_c: int) -> None:
        super().__init__()
        self.conv = nn.Conv2d(in_c, out_c, 1, stride=1, padding=0, bias=False)
        self.bn = nn.BatchNorm2d(out_c)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.bn(self.conv(x))


class _OSLightConv3x3(nn.Module):
    def __init__(self, in_c: int, out_c: int) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(in_c, out_c, 1, stride=1, padding=0, bias=False)
        self.conv2 = nn.Conv2d(out_c, out_c, 3, stride=1, padding=1, bias=False, groups=out_c)
        self.bn = nn.BatchNorm2d(out_c)
        self.relu = nn.ReLU(inplace=True)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.relu(self.bn(self.conv2(self.conv1(x))))


class _OSChannelGate(nn.Module):
    def __init__(self, in_c: int, reduction: int = 16) -> None:
        super().__init__()
        self.global_avgpool = nn.AdaptiveAvgPool2d(1)
        self.fc1 = nn.Conv2d(in_c, in_c // reduction, 1, bias=True)
        self.relu = nn.ReLU(inplace=True)
        self.fc2 = nn.Conv2d(in_c // reduction, in_c, 1, bias=True)
        self.gate_activation = nn.Sigmoid()

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return x * self.gate_activation(self.fc2(self.relu(self.fc1(self.global_avgpool(x)))))


class _OSBlock(nn.Module):
    def __init__(self, in_c: int, out_c: int, bottleneck_reduction: int = 4) -> None:
        super().__init__()
        mid_c = out_c // bottleneck_reduction
        self.conv1 = _OSConv1x1(in_c, mid_c)
        self.conv2a = _OSLightConv3x3(mid_c, mid_c)
        self.conv2b = nn.Sequential(_OSLightConv3x3(mid_c, mid_c), _OSLightConv3x3(mid_c, mid_c))
        self.conv2c = nn.Sequential(_OSLightConv3x3(mid_c, mid_c), _OSLightConv3x3(mid_c, mid_c), _OSLightConv3x3(mid_c, mid_c))
        self.conv2d = nn.Sequential(_OSLightConv3x3(mid_c, mid_c), _OSLightConv3x3(mid_c, mid_c), _OSLightConv3x3(mid_c, mid_c), _OSLightConv3x3(mid_c, mid_c))
        self.gate = _OSChannelGate(mid_c)
        self.conv3 = _OSConv1x1Linear(mid_c, out_c)
        self.downsample = _OSConv1x1Linear(in_c, out_c) if in_c != out_c else None

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        identity = x if self.downsample is None else self.downsample(x)
        x1 = self.conv1(x)
        x2 = self.gate(self.conv2a(x1)) + self.gate(self.conv2b(x1)) + self.gate(self.conv2c(x1)) + self.gate(self.conv2d(x1))
        return F.relu(self.conv3(x2) + identity)


class _OSNet(nn.Module):
    """Pure-PyTorch OSNet backbone matching official MSMT17 weights without external Re-ID packages."""

    _ARCH_CHANNELS = {
        "osnet_x0_25": (16, 64, 96, 128),
        "osnet_x0_5": (32, 128, 192, 256),
        "osnet_x0_75": (48, 192, 288, 384),
        "osnet_x1_0": (64, 256, 384, 512),
    }

    def __init__(self, arch: str = "osnet_x1_0", feature_dim: int = 512) -> None:
        super().__init__()
        ch = self._ARCH_CHANNELS[arch]
        self.conv1 = _OSConvLayer(3, ch[0], 7, s=2, p=3)
        self.maxpool = nn.MaxPool2d(3, stride=2, padding=1)
        self.conv2 = nn.Sequential(_OSBlock(ch[0], ch[1]), _OSBlock(ch[1], ch[1]), nn.Sequential(_OSConv1x1(ch[1], ch[1]), nn.AvgPool2d(2, stride=2)))
        self.conv3 = nn.Sequential(_OSBlock(ch[1], ch[2]), _OSBlock(ch[2], ch[2]), nn.Sequential(_OSConv1x1(ch[2], ch[2]), nn.AvgPool2d(2, stride=2)))
        self.conv4 = nn.Sequential(_OSBlock(ch[2], ch[3]), _OSBlock(ch[3], ch[3]))
        self.conv5 = _OSConv1x1(ch[3], ch[3])
        self.global_avgpool = nn.AdaptiveAvgPool2d(1)
        self.fc = nn.Sequential(nn.Linear(ch[3], feature_dim), nn.BatchNorm1d(feature_dim), nn.ReLU(inplace=True))

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = self.maxpool(self.conv1(x))
        x = self.conv5(self.conv4(self.conv3(self.conv2(x))))
        return self.fc(self.global_avgpool(x).flatten(1))


def _extract_torso_color_descriptor(
    frame: np.ndarray,
    bbox: tuple[float, float, float, float],
) -> Optional[np.ndarray]:
    """Extract illumination-robust center-torso/leg HSV+LAB color vector; returns None on tiny or blank synthetic crops."""
    if frame is None:
        return None
    fh, fw = frame.shape[:2]
    x1 = max(0, int(round(bbox[0])))
    y1 = max(0, int(round(bbox[1])))
    x2 = min(fw, int(round(bbox[2])))
    y2 = min(fh, int(round(bbox[3])))
    if (x2 - x1) < 24 or (y2 - y1) < 40:
        return None
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0 or float(crop.std()) < 4.0:
        return None
    csz = cv2.resize(crop, (64, 128), interpolation=cv2.INTER_AREA)[:, 12:52]
    hsv = cv2.cvtColor(csz, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(csz, cv2.COLOR_BGR2LAB)
    parts: list[np.ndarray] = []
    for r0, r1 in ((16, 68), (68, 116)):
        hh = cv2.calcHist([hsv[r0:r1]], [0, 1], None, [10, 4], [0, 180, 0, 256]).flatten()
        lh = cv2.calcHist([lab[r0:r1]], [1, 2], None, [6, 6], [0, 256, 0, 256]).flatten()
        parts.append(hh / max(1e-6, float(np.linalg.norm(hh))))
        parts.append(lh / max(1e-6, float(np.linalg.norm(lh))))
    vec = np.concatenate(parts).astype(np.float32)
    nrm = float(np.linalg.norm(vec))
    if nrm <= 1e-6:
        return None
    return vec / nrm


def _extract_torso_color_descriptor(
    frame: np.ndarray,
    bbox: tuple[float, float, float, float],
) -> Optional[np.ndarray]:
    """Extract illumination-robust center-torso/leg HSV+LAB color vector; returns None on tiny or blank synthetic crops."""
    if frame is None:
        return None
    fh, fw = frame.shape[:2]
    x1 = max(0, int(round(bbox[0])))
    y1 = max(0, int(round(bbox[1])))
    x2 = min(fw, int(round(bbox[2])))
    y2 = min(fh, int(round(bbox[3])))
    if (x2 - x1) < 24 or (y2 - y1) < 40:
        return None
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0 or float(crop.std()) < 4.0:
        return None
    csz = cv2.resize(crop, (64, 128), interpolation=cv2.INTER_AREA)[:, 12:52]
    hsv = cv2.cvtColor(csz, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(csz, cv2.COLOR_BGR2LAB)
    parts: list[np.ndarray] = []
    for r0, r1 in ((16, 68), (68, 116)):
        hh = cv2.calcHist([hsv[r0:r1]], [0, 1], None, [10, 4], [0, 180, 0, 256]).flatten()
        lh = cv2.calcHist([lab[r0:r1]], [1, 2], None, [6, 6], [0, 256, 0, 256]).flatten()
        parts.append(hh / max(1e-6, float(np.linalg.norm(hh))))
        parts.append(lh / max(1e-6, float(np.linalg.norm(lh))))
    vec = np.concatenate(parts).astype(np.float32)
    nrm = float(np.linalg.norm(vec))
    if nrm <= 1e-6:
        return None
    return vec / nrm


def _extract_torso_color_descriptor(
    frame: np.ndarray,
    bbox: tuple[float, float, float, float],
) -> Optional[np.ndarray]:
    """Extract illumination-robust center-torso/leg HSV+LAB color vector; returns None on tiny or blank synthetic crops."""
    if frame is None:
        return None
    fh, fw = frame.shape[:2]
    x1 = max(0, int(round(bbox[0])))
    y1 = max(0, int(round(bbox[1])))
    x2 = min(fw, int(round(bbox[2])))
    y2 = min(fh, int(round(bbox[3])))
    if (x2 - x1) < 24 or (y2 - y1) < 40:
        return None
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0 or float(crop.std()) < 4.0:
        return None
    csz = cv2.resize(crop, (64, 128), interpolation=cv2.INTER_AREA)[:, 12:52]
    hsv = cv2.cvtColor(csz, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(csz, cv2.COLOR_BGR2LAB)
    parts: list[np.ndarray] = []
    for r0, r1 in ((16, 68), (68, 116)):
        hh = cv2.calcHist([hsv[r0:r1]], [0, 1], None, [10, 4], [0, 180, 0, 256]).flatten()
        lh = cv2.calcHist([lab[r0:r1]], [1, 2], None, [6, 6], [0, 256, 0, 256]).flatten()
        parts.append(hh / max(1e-6, float(np.linalg.norm(hh))))
        parts.append(lh / max(1e-6, float(np.linalg.norm(lh))))
    vec = np.concatenate(parts).astype(np.float32)
    nrm = float(np.linalg.norm(vec))
    if nrm <= 1e-6:
        return None
    return vec / nrm


def _extract_torso_color_descriptor(
    frame: np.ndarray,
    bbox: tuple[float, float, float, float],
) -> Optional[np.ndarray]:
    """Extract illumination-robust center-torso/leg HSV+LAB color vector; returns None on tiny or blank synthetic crops."""
    if frame is None:
        return None
    fh, fw = frame.shape[:2]
    x1 = max(0, int(round(bbox[0])))
    y1 = max(0, int(round(bbox[1])))
    x2 = min(fw, int(round(bbox[2])))
    y2 = min(fh, int(round(bbox[3])))
    if (x2 - x1) < 24 or (y2 - y1) < 40:
        return None
    crop = frame[y1:y2, x1:x2]
    if crop.size == 0 or float(crop.std()) < 4.0:
        return None
    csz = cv2.resize(crop, (64, 128), interpolation=cv2.INTER_AREA)[:, 12:52]
    hsv = cv2.cvtColor(csz, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(csz, cv2.COLOR_BGR2LAB)
    parts: list[np.ndarray] = []
    for r0, r1 in ((16, 68), (68, 116)):
        hh = cv2.calcHist([hsv[r0:r1]], [0, 1], None, [10, 4], [0, 180, 0, 256]).flatten()
        lh = cv2.calcHist([lab[r0:r1]], [1, 2], None, [6, 6], [0, 256, 0, 256]).flatten()
        parts.append(hh / max(1e-6, float(np.linalg.norm(hh))))
        parts.append(lh / max(1e-6, float(np.linalg.norm(lh))))
    vec = np.concatenate(parts).astype(np.float32)
    nrm = float(np.linalg.norm(vec))
    if nrm <= 1e-6:
        return None
    return vec / nrm


@dataclass
class _ReIDGalleryEntry:
    track_id: int
    embeddings: list[np.ndarray]
    mean_emb: np.ndarray
    last_seen_ts: float
    last_bbox: tuple[float, float, float, float]
    seen_frames: int = 0
    recent_embs: deque = field(default_factory=lambda: deque(maxlen=6))
    color_embs: deque = field(default_factory=lambda: deque(maxlen=6))
    last_camera_id: str = "cam_01"
    first_seen_by_cam: dict[str, float] = field(default_factory=dict)
    last_seen_by_cam: dict[str, float] = field(default_factory=dict)
    last_bbox_by_cam: dict[str, tuple[float, float, float, float]] = field(default_factory=dict)
    last_region_by_cam: dict[str, str] = field(default_factory=dict)
    last_direction_by_cam: dict[str, Optional[str]] = field(default_factory=dict)
    last_speed_by_cam: dict[str, float] = field(default_factory=dict)
    is_moving_by_cam: dict[str, bool] = field(default_factory=dict)
    last_moving_ts_by_cam: dict[str, float] = field(default_factory=dict)
    last_moving_region_by_cam: dict[str, str] = field(default_factory=dict)
    last_moving_dir_by_cam: dict[str, Optional[str]] = field(default_factory=dict)
    live_emb_by_cam: dict[str, np.ndarray] = field(default_factory=dict)
    cam_mean_emb: dict[str, np.ndarray] = field(default_factory=dict)
    cam_emb_count: dict[str, int] = field(default_factory=dict)
    ever_moved: bool = False
    ever_full_body: bool = False
    max_aspect_ratio: float = 0.0
    camera_visits: list[dict[str, Any]] = field(default_factory=list)

    def add_embedding(
        self,
        emb: np.ndarray,
        max_embs: int = 12,
        recent_max: int = 6,
        color_emb: Optional[np.ndarray] = None,
        min_proto_sim: float = 0.55,
    ) -> bool:
        if self.recent_embs.maxlen != recent_max:
            self.recent_embs = deque(self.recent_embs, maxlen=recent_max)
        if not self.embeddings:
            self.embeddings.append(emb.copy())
            self.recent_embs.append(emb.copy())
        else:
            sims = [float(np.dot(emb, e)) for e in self.embeddings]
            best_i = int(np.argmax(sims))
            best_sim = sims[best_i]
            mean_sim = float(np.dot(emb, self.mean_emb))
            # Gallery purity guard: reject unrelated crops while allowing multi-angle rotation of the tracked person
            if max(best_sim, mean_sim) < min_proto_sim:
                return False
            self.recent_embs.append(emb.copy())
            if len(self.embeddings) < max_embs and best_sim < 0.90:
                self.embeddings.append(emb.copy())
            else:
                blended = 0.80 * self.embeddings[best_i] + 0.20 * emb
                blended /= max(1e-6, float(np.linalg.norm(blended)))
                self.embeddings[best_i] = blended.astype(np.float32)
        if color_emb is not None:
            if not self.color_embs or max(float(np.dot(color_emb, c)) for c in self.color_embs) >= 0.52:
                self.color_embs.append(color_emb.copy())
        m = np.mean(np.stack(self.embeddings), axis=0).astype(np.float32)
        m /= max(1e-6, float(np.linalg.norm(m)))
        self.mean_emb = m
        return True

    def update_cam_emb(self, camera_id: str, emb: np.ndarray) -> None:
        v = np.asarray(emb, dtype=np.float32)
        n = float(np.linalg.norm(v))
        if n < 1e-6:
            return
        v = (v / n).astype(np.float32)
        self.live_emb_by_cam[camera_id] = v.copy()
        prev = self.cam_mean_emb.get(camera_id)
        cnt = int(self.cam_emb_count.get(camera_id, 0))
        if prev is None or cnt <= 0:
            self.cam_mean_emb[camera_id] = v.copy()
            self.cam_emb_count[camera_id] = 1
        else:
            alpha = (1.0 / float(cnt + 1)) if cnt < 4 else 0.25
            blended = (1.0 - alpha) * prev + alpha * v
            bn = float(np.linalg.norm(blended))
            if bn > 1e-6:
                self.cam_mean_emb[camera_id] = (blended / bn).astype(np.float32)
            self.cam_emb_count[camera_id] = cnt + 1

    def match_score(self, q_vec: np.ndarray) -> float:
        all_protos = self.embeddings + list(self.recent_embs)
        if not all_protos:
            return 0.0
        sims = sorted((float(np.dot(q_vec, e)) for e in all_protos), reverse=True)
        top2_mean = sims[0] if len(sims) == 1 else 0.5 * (sims[0] + sims[1])
        return 0.85 * sims[0] + 0.15 * top2_mean

    def color_score(self, q_col: Optional[np.ndarray]) -> Optional[float]:
        if q_col is None or not self.color_embs:
            return None
        return max(float(np.dot(q_col, c)) for c in self.color_embs)

    def record_visit(
        self,
        camera_id: str,
        timestamp_s: float,
        from_camera_id: Optional[str] = None,
        transit_s: Optional[float] = None,
        raw_sim: Optional[float] = None,
        context_boost: float = 0.0,
    ) -> None:
        ts_r = round(float(timestamp_s), 3)
        if camera_id not in self.first_seen_by_cam:
            self.first_seen_by_cam[camera_id] = ts_r
        if from_camera_id is None:
            for visit in reversed(self.camera_visits[-8:]):
                if visit["camera_id"] == camera_id and (ts_r - float(visit["last_ts"])) <= 5.0:
                    visit["last_ts"] = max(float(visit["last_ts"]), ts_r)
                    return
        else:
            for visit in reversed(self.camera_visits[-8:]):
                if (
                    visit["camera_id"] == camera_id
                    and (ts_r - float(visit["last_ts"])) <= 2.5
                    and (transit_s == 0.0 or visit.get("from_camera_id") is None)
                ):
                    visit["last_ts"] = max(float(visit["last_ts"]), ts_r)
                    visit["from_camera_id"] = from_camera_id
                    visit["transit_s"] = round(float(transit_s), 3) if transit_s is not None else 0.0
                    visit["raw_sim"] = round(float(raw_sim), 4) if raw_sim is not None else visit.get("raw_sim")
                    visit["context_boost"] = round(float(context_boost), 4)
                    return
        self.camera_visits.append(
            {
                "camera_id": camera_id,
                "first_ts": ts_r,
                "last_ts": ts_r,
                "from_camera_id": from_camera_id,
                "transit_s": round(float(transit_s), 3) if transit_s is not None else None,
                "raw_sim": round(float(raw_sim), 4) if raw_sim is not None else None,
                "context_boost": round(float(context_boost), 4),
                "last_region": self.last_region_by_cam.get(camera_id),
                "last_direction": self.last_direction_by_cam.get(camera_id),
            }
        )


@dataclass(frozen=True)
class CameraTransitionRule:
    """Expected spatial/temporal handover link between two camera views."""

    from_camera: str
    to_camera: str
    exit_directions: tuple[str, ...] = ()
    exit_regions: tuple[str, ...] = ()
    min_transit_s: float = 0.0
    max_transit_s: float = 90.0
    allow_overlap: bool = False


class GlobalReIDRegistry:
    """Thread-safe shared gallery, global ID allocator, and cross-camera transition context."""

    def __init__(
        self,
        reid_cfg: Optional[dict[str, Any]] = None,
        topology_cfg: Optional[dict[str, Any]] = None,
    ) -> None:
        rcfg = reid_cfg or {}
        tcfg = topology_cfg or {}
        self._lock = threading.RLock()
        self._next_id = 1
        self._gallery: dict[int, _ReIDGalleryEntry] = {}
        self._present_by_camera: dict[str, set[int]] = {}
        self._alive_by_camera: dict[str, set[int]] = {}
        self._cross_capable_by_camera: dict[str, set[int]] = {}
        self._pending_remaps_by_camera: dict[str, dict[int, int]] = {}
        self._coexisted_pairs: set[tuple[int, int]] = set()
        self._learned_transitions: Counter = Counter()
        self.handoff_events: list[dict[str, Any]] = []

        self.cross_cam_enabled = bool(rcfg.get("cross_cam_enabled", True))
        self.cross_cam_sim_thresh = float(rcfg.get("cross_cam_sim_thresh", 0.73))
        self.cross_cam_min_raw_sim = float(rcfg.get("cross_cam_min_raw_sim", 0.72))
        self.cross_cam_color_min_sim = float(rcfg.get("cross_cam_color_min_sim", 0.52))
        self.cross_cam_max_age_s = float(rcfg.get("cross_cam_max_age_s", 1800.0))
        self.cross_cam_recent_s = float(rcfg.get("cross_cam_recent_s", 45.0))
        self.cross_cam_active_block_s = float(rcfg.get("cross_cam_active_block_s", 2.0))
        self.cross_cam_link_boost = float(rcfg.get("cross_cam_link_boost", 0.01))
        self.cross_cam_dir_boost = float(rcfg.get("cross_cam_dir_boost", 0.01))
        self.cross_cam_region_boost = float(rcfg.get("cross_cam_region_boost", 0.01))
        self.cross_cam_recent_boost = float(rcfg.get("cross_cam_recent_boost", 0.01))
        self.cross_cam_max_boost = float(rcfg.get("cross_cam_max_boost", 0.02))
        self.cross_cam_allow_overlap = bool(rcfg.get("cross_cam_allow_overlap", True))
        self.cross_cam_moving_only = bool(rcfg.get("cross_cam_moving_only", True))
        self.cross_cam_overlap_sim_thresh = float(rcfg.get("cross_cam_overlap_sim_thresh", 0.75))
        self.cross_cam_overlap_margin = float(rcfg.get("cross_cam_overlap_margin", 0.05))
        self.cross_cam_overlap_recheck_interval_s = float(rcfg.get("cross_cam_overlap_recheck_interval_s", 0.20))
        self.cross_cam_overlap_confirm_hits = int(rcfg.get("cross_cam_overlap_confirm_hits", 2))
        self.cross_cam_overlap_fast_sim = float(rcfg.get("cross_cam_overlap_fast_sim", 0.76))

        self._transitions: dict[tuple[str, str], CameraTransitionRule] = {}
        for item in tcfg.get("transitions", []) or []:
            fc = str(item["from_camera"])
            tc = str(item["to_camera"])
            rule = CameraTransitionRule(
                from_camera=fc,
                to_camera=tc,
                exit_directions=tuple(str(x) for x in item.get("exit_directions", ()) or ()),
                exit_regions=tuple(str(x) for x in item.get("exit_regions", ()) or ()),
                min_transit_s=float(item.get("min_transit_s", 0.0)),
                max_transit_s=float(item.get("max_transit_s", 90.0)),
                allow_overlap=bool(item.get("allow_overlap", False)),
            )
            self._transitions[(fc, tc)] = rule
            if bool(item.get("bidirectional", False)) and (tc, fc) not in self._transitions:
                self._transitions[(tc, fc)] = CameraTransitionRule(
                    from_camera=tc,
                    to_camera=fc,
                    exit_directions=tuple(str(x) for x in item.get("reverse_exit_directions", ()) or ()),
                    exit_regions=tuple(str(x) for x in item.get("reverse_exit_regions", ()) or ()),
                    min_transit_s=rule.min_transit_s,
                    max_transit_s=rule.max_transit_s,
                    allow_overlap=rule.allow_overlap,
                )

    def allocate_id(self) -> int:
        with self._lock:
            gid = self._next_id
            self._next_id += 1
            return gid

    def set_camera_active_ids(
        self,
        camera_id: str,
        present_ids: set[int],
        alive_ids: Optional[set[int]] = None,
        cross_capable_ids: Optional[set[int]] = None,
    ) -> None:
        with self._lock:
            self._present_by_camera[camera_id] = set(present_ids)
            self._alive_by_camera[camera_id] = set(alive_ids) if alive_ids is not None else set(present_ids)
            if cross_capable_ids is not None:
                self._cross_capable_by_camera[camera_id] = set(cross_capable_ids)
            else:
                self._cross_capable_by_camera[camera_id] = set(present_ids)

    def is_active_elsewhere(self, gid: int, cur_cam: str) -> list[str]:
        with self._lock:
            return [cam for cam, ids in self._present_by_camera.items() if cam != cur_cam and gid in ids]

    def is_active_anywhere(self, gid: int) -> bool:
        with self._lock:
            return any(gid in ids for ids in self._alive_by_camera.values())

    def get_transition(self, from_cam: str, to_cam: str) -> Optional[CameraTransitionRule]:
        return self._transitions.get((from_cam, to_cam))

    def allow_overlap_between(self, cam_a: str, cam_b: str) -> bool:
        with self._lock:
            rule = self._transitions.get((cam_a, cam_b)) or self._transitions.get((cam_b, cam_a))
            if rule is not None:
                return bool(rule.allow_overlap)
            return bool(self.cross_cam_allow_overlap)

    def has_overlap_partner(self, cur_cam: str) -> bool:
        with self._lock:
            return any(
                cam != cur_cam and bool(ids) and self.allow_overlap_between(cam, cur_cam)
                for cam, ids in self._present_by_camera.items()
            )

    def has_unmerged_lower_overlap_candidate(self, cur_cam: str, cur_gid: int) -> bool:
        """Return True if any overlapping camera has an active cross-capable track < cur_gid not yet in cur_cam."""
        with self._lock:
            cur_present = self._present_by_camera.get(cur_cam, set())
            for cam, ids in self._present_by_camera.items():
                if cam == cur_cam or not ids or not self.allow_overlap_between(cam, cur_cam):
                    continue
                if cur_gid in ids:
                    continue
                cap_ids = self._cross_capable_by_camera.get(cam, ids)
                if any(gid < cur_gid and gid not in cur_present for gid in cap_ids):
                    return True
            return False

    def pop_pending_remaps(self, camera_id: str) -> dict[int, int]:
        with self._lock:
            return dict(self._pending_remaps_by_camera.pop(camera_id, {}))

    def record_coexistence(self, boxes_by_gid: dict[int, tuple[float, float, float, float]]) -> None:
        """Record pairs of spatially disjoint confirmed IDs visible simultaneously in the same camera."""
        if len(boxes_by_gid) < 2:
            return
        items = sorted((int(g), b) for g, b in boxes_by_gid.items() if g > 0)
        with self._lock:
            n_it = len(items)
            for i in range(n_it):
                ga, ba = items[i]
                ax1, ay1, ax2, ay2 = ba
                area_a = max(1.0, ax2 - ax1) * max(1.0, ay2 - ay1)
                for j in range(i + 1, n_it):
                    gb, bb = items[j]
                    if (ga, gb) in self._coexisted_pairs:
                        continue
                    bx1, by1, bx2, by2 = bb
                    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
                    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
                    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
                    area_b = max(1.0, bx2 - bx1) * max(1.0, by2 - by1)
                    iou = inter / max(1.0, area_a + area_b - inter)
                    if iou < 0.15:
                        self._coexisted_pairs.add((ga, gb))

    def have_coexisted(self, gid_a: int, gid_b: int) -> bool:
        """Return True if gid_a and gid_b are proven distinct people (coexisted disjointly in any camera)."""
        if gid_a <= 0 or gid_b <= 0 or gid_a == gid_b:
            return False
        pk = (gid_a, gid_b) if gid_a < gid_b else (gid_b, gid_a)
        with self._lock:
            if pk in self._coexisted_pairs:
                return True
            return any(gid_a in ids and gid_b in ids for ids in self._present_by_camera.values())

    def prune_coexistence(self, live_gids: set[int]) -> None:
        with self._lock:
            if self._coexisted_pairs:
                self._coexisted_pairs = {p for p in self._coexisted_pairs if p[0] in live_gids and p[1] in live_gids}

    def merge_entries(
        self,
        src_gid: int,
        dst_gid: int,
        max_embs: int = 12,
        recent_max: int = 6,
        initiator_cam: Optional[str] = None,
    ) -> bool:
        with self._lock:
            if src_gid == dst_gid:
                return True
            if self.have_coexisted(src_gid, dst_gid):
                return False
            # Transfer coexistence invariants transitively from src_gid -> dst_gid
            if self._coexisted_pairs:
                remapped_pairs: set[tuple[int, int]] = set()
                for pa, pb in self._coexisted_pairs:
                    na = dst_gid if pa == src_gid else pa
                    nb = dst_gid if pb == src_gid else pb
                    if na != nb:
                        remapped_pairs.add((na, nb) if na < nb else (nb, na))
                self._coexisted_pairs = remapped_pairs
            for cam_k, rmap in self._pending_remaps_by_camera.items():
                for old_k, target_v in list(rmap.items()):
                    if target_v == src_gid:
                        rmap[old_k] = dst_gid
            for cam_k in set(self._present_by_camera.keys()) | set(self._alive_by_camera.keys()):
                pres = self._present_by_camera.get(cam_k)
                aliv = self._alive_by_camera.get(cam_k)
                cap = self._cross_capable_by_camera.get(cam_k)
                in_pres = pres is not None and src_gid in pres
                in_aliv = aliv is not None and src_gid in aliv
                if in_pres or in_aliv:
                    if in_pres and pres is not None:
                        pres.discard(src_gid)
                        pres.add(dst_gid)
                    if in_aliv and aliv is not None:
                        aliv.discard(src_gid)
                        aliv.add(dst_gid)
                    if cap is not None and src_gid in cap:
                        cap.discard(src_gid)
                        cap.add(dst_gid)
                    if cam_k != initiator_cam:
                        self._pending_remaps_by_camera.setdefault(cam_k, {})[src_gid] = dst_gid
            src = self._gallery.pop(src_gid, None)
            dst = self._gallery.get(dst_gid)
            if src is None or dst is None:
                return True
            # Stricter purity threshold (0.64) during cross-camera merge so different people never pollute dst
            for emb in src.embeddings[:4]:
                dst.add_embedding(emb, max_embs=max_embs, recent_max=recent_max, min_proto_sim=0.68)
            for c_emb in list(src.color_embs)[:3]:
                if not dst.color_embs or max(float(np.dot(c_emb, dc)) for dc in dst.color_embs) >= 0.56:
                    dst.color_embs.append(c_emb.copy())
            dst.ever_moved = dst.ever_moved or src.ever_moved
            dst.ever_full_body = dst.ever_full_body or src.ever_full_body
            dst.max_aspect_ratio = max(dst.max_aspect_ratio, src.max_aspect_ratio)
            for cam_v, fts in src.first_seen_by_cam.items():
                dst.first_seen_by_cam[cam_v] = min(fts, dst.first_seen_by_cam.get(cam_v, fts))
            for cam_v, ts_v in src.last_seen_by_cam.items():
                if ts_v > dst.last_seen_by_cam.get(cam_v, -1e9):
                    dst.last_seen_by_cam[cam_v] = ts_v
                    if cam_v in src.last_bbox_by_cam:
                        dst.last_bbox_by_cam[cam_v] = src.last_bbox_by_cam[cam_v]
                    if cam_v in src.last_region_by_cam:
                        dst.last_region_by_cam[cam_v] = src.last_region_by_cam[cam_v]
                    if cam_v in src.last_direction_by_cam:
                        dst.last_direction_by_cam[cam_v] = src.last_direction_by_cam[cam_v]
                    if cam_v in src.live_emb_by_cam:
                        dst.live_emb_by_cam[cam_v] = src.live_emb_by_cam[cam_v]
                    if cam_v in src.cam_mean_emb:
                        dst.cam_mean_emb[cam_v] = src.cam_mean_emb[cam_v]
                        dst.cam_emb_count[cam_v] = src.cam_emb_count.get(cam_v, 1)
            for cam_v, ts_m in src.last_moving_ts_by_cam.items():
                if ts_m > dst.last_moving_ts_by_cam.get(cam_v, -1e9):
                    dst.last_moving_ts_by_cam[cam_v] = ts_m
                    if cam_v in src.last_moving_region_by_cam:
                        dst.last_moving_region_by_cam[cam_v] = src.last_moving_region_by_cam[cam_v]
                    if cam_v in src.last_moving_dir_by_cam:
                        dst.last_moving_dir_by_cam[cam_v] = src.last_moving_dir_by_cam[cam_v]
            dst_visited_cams = {v["camera_id"] for v in dst.camera_visits}
            for sv in src.camera_visits:
                scam = sv["camera_id"]
                if scam not in dst_visited_cams:
                    dst.camera_visits.append(dict(sv))
                    dst_visited_cams.add(scam)
            dst.camera_visits.sort(key=lambda v: float(v.get("first_ts", 0.0)))
            for ho in self.handoff_events:
                if ho.get("track_id") == src_gid:
                    ho["track_id"] = dst_gid
            return True

    def score_cross_camera(
        self,
        entry: _ReIDGalleryEntry,
        cur_cam: str,
        timestamp_s: float,
        raw_sim: float,
        q_color: Optional[np.ndarray] = None,
        q_moving: Optional[bool] = None,
        q_age_s: float = 0.0,
        q_ar: float = 2.0,
        q_vec: Optional[np.ndarray] = None,
    ) -> tuple[bool, float, float, Optional[str], float]:
        with self._lock:
            col_sim = entry.color_score(q_color)
            if col_sim is not None and col_sim < self.cross_cam_color_min_sim:
                return False, -1.0, 0.0, entry.last_camera_id, 0.0

            app_sim = min(raw_sim, 0.88 * raw_sim + 0.12 * col_sim) if col_sim is not None else raw_sim

            other_active = self.is_active_elsewhere(entry.track_id, cur_cam)
            if other_active:
                prev_cam = max(
                    other_active,
                    key=lambda oc: float(entry.last_seen_by_cam.get(oc, entry.last_seen_ts)),
                )
                prev_seen_ts = entry.last_seen_by_cam.get(prev_cam, entry.last_seen_ts)
                dt_transit = max(0.0, float(timestamp_s) - float(prev_seen_ts))
                can_overlap = any(self.allow_overlap_between(oc, cur_cam) for oc in other_active)
                if not can_overlap:
                    # Strict Mutual Exclusivity when overlap disabled
                    return False, -1.0, 0.0, prev_cam, dt_transit

                # Physical Motion-State Parity Check (prevents seated desk ID34 from matching a walker!)
                if q_moving is not None:
                    other_moving = any(
                        entry.is_moving_by_cam.get(oc, False)
                        or (float(timestamp_s) - float(entry.last_moving_ts_by_cam.get(oc, -1e9))) <= 3.5
                        for oc in other_active
                    )
                    other_long_static = all(
                        (not entry.is_moving_by_cam.get(oc, False))
                        and (float(timestamp_s) - float(entry.first_seen_by_cam.get(oc, timestamp_s))) >= 3.0
                        and (float(timestamp_s) - float(entry.last_moving_ts_by_cam.get(oc, -1e9))) > 4.0
                        for oc in other_active
                    )
                    if self.cross_cam_moving_only:
                        # Option 1 (Moving-Only Cross-Camera Re-ID): never merge stationary seated desks across cameras!
                        if (not q_moving) or (not other_moving):
                            return False, -1.0, 0.0, prev_cam, 0.0
                    else:
                        if q_moving and other_long_static:
                            return False, -1.0, 0.0, prev_cam, 0.0
                        if (not q_moving) and q_age_s >= 2.5 and other_moving:
                            return False, -1.0, 0.0, prev_cam, 0.0
                        if (not q_moving) and (not other_moving):
                            if raw_sim < self.cross_cam_overlap_sim_thresh:
                                return False, -1.0, 0.0, prev_cam, 0.0

                # Per-camera stable EMA consistency check against OTHER active cameras only (no self-echo, no noise spikes)
                if q_vec is not None:
                    other_vecs = [
                        entry.cam_mean_emb[oc] if oc in entry.cam_mean_emb else entry.live_emb_by_cam[oc]
                        for oc in other_active
                        if oc in entry.cam_mean_emb or oc in entry.live_emb_by_cam
                    ]
                    min_live_sim = 0.70 if q_moving else self.cross_cam_overlap_sim_thresh
                    if other_vecs and max(float(np.dot(q_vec, lv)) for lv in other_vecs) < min_live_sim:
                        return False, -1.0, 0.0, prev_cam, 0.0

                sync_move_boost = 0.0
                if (
                    q_moving is True
                    and raw_sim >= self.cross_cam_min_raw_sim
                    and any(
                        entry.is_moving_by_cam.get(oc, False)
                        or (float(timestamp_s) - float(entry.last_moving_ts_by_cam.get(oc, -1e9))) <= 3.5
                        for oc in other_active
                    )
                ):
                    sync_move_boost = 0.02
                eff_sc = min(1.0, app_sim + sync_move_boost)
                if raw_sim < self.cross_cam_min_raw_sim or eff_sc < self.cross_cam_overlap_sim_thresh:
                    return False, -1.0, 0.0, prev_cam, 0.0
                return True, eff_sc, sync_move_boost, prev_cam, 0.0

            prev_cam = entry.last_camera_id
            if prev_cam == cur_cam:
                others = [(ts_v, cam_v) for cam_v, ts_v in entry.last_seen_by_cam.items() if cam_v != cur_cam]
                if not others:
                    return False, -1.0, 0.0, prev_cam, 0.0
                prev_cam = max(others)[1]

            prev_seen_ts = entry.last_seen_by_cam.get(prev_cam, entry.last_seen_ts)
            dt_transit = max(0.0, float(timestamp_s) - float(prev_seen_ts))
            if dt_transit > self.cross_cam_max_age_s or raw_sim < self.cross_cam_min_raw_sim:
                return False, -1.0, 0.0, prev_cam, dt_transit

            # 1-frame YOLO blink guard: a track STILL ALIVE in prev_cam's tracker that just blinked (<1.0s) or wasn't moving
            # has NOT departed prev_cam — block it from sneaking through the non-overlap path and duplicating an ID!
            if entry.track_id in self._alive_by_camera.get(prev_cam, set()):
                prev_was_mov = entry.is_moving_by_cam.get(prev_cam, False) or (
                    (float(timestamp_s) - float(entry.last_moving_ts_by_cam.get(prev_cam, -1e9))) <= 2.5
                )
                if dt_transit < 1.0 or (not prev_was_mov):
                    return False, -1.0, 0.0, prev_cam, dt_transit

            if self.cross_cam_moving_only:
                # Option 1 (Moving-Only Cross-Camera Re-ID): only moving walkers trigger cross-camera handoffs
                if (q_moving is not True) or (not entry.ever_moved):
                    return False, -1.0, 0.0, prev_cam, dt_transit
                # Block stale >90s gallery ghosts unless near-identical appearance (>=0.84)
                if dt_transit > 90.0 and raw_sim < 0.84:
                    return False, -1.0, 0.0, prev_cam, dt_transit
            else:
                # Physical Handoff Law: A stationary person who NEVER moved cannot teleport to another camera as stationary!
                if q_moving is False and (not entry.ever_moved):
                    if raw_sim < 0.84 or (col_sim is not None and col_sim < 0.75):
                        return False, -1.0, 0.0, prev_cam, dt_transit
                # Prevent stationary seated boxes from stealing a departed walker's ID
                if q_moving is False and q_age_s >= 2.0 and entry.ever_moved and q_ar < 1.62:
                    return False, -1.0, 0.0, prev_cam, dt_transit

            rule = self.get_transition(prev_cam, cur_cam)
            if rule is not None and (not rule.allow_overlap) and dt_transit < rule.min_transit_s:
                return False, -1.0, 0.0, prev_cam, dt_transit

            boost = 0.0
            if raw_sim >= self.cross_cam_min_raw_sim:
                if rule is not None and rule.min_transit_s <= dt_transit <= rule.max_transit_s:
                    boost += self.cross_cam_link_boost
                    prev_dir = entry.last_direction_by_cam.get(prev_cam) or entry.last_moving_dir_by_cam.get(prev_cam)
                    prev_reg = entry.last_region_by_cam.get(prev_cam) or entry.last_moving_region_by_cam.get(prev_cam)
                    if rule.exit_directions and prev_dir in rule.exit_directions:
                        boost += self.cross_cam_dir_boost
                    if rule.exit_regions and prev_reg in rule.exit_regions:
                        boost += self.cross_cam_region_boost
                else:
                    if dt_transit <= self.cross_cam_recent_s:
                        boost += self.cross_cam_recent_boost
                    if self._learned_transitions.get((prev_cam, cur_cam), 0) > 0:
                        boost += self.cross_cam_link_boost
                    was_moving = (
                        entry.is_moving_by_cam.get(prev_cam, False)
                        or (float(timestamp_s) - float(entry.last_moving_ts_by_cam.get(prev_cam, -1e9))) <= 30.0
                        or entry.last_direction_by_cam.get(prev_cam) is not None
                        or entry.last_moving_dir_by_cam.get(prev_cam) is not None
                    )
                    if was_moving:
                        boost += self.cross_cam_dir_boost
                    exit_reg = entry.last_moving_region_by_cam.get(prev_cam) or entry.last_region_by_cam.get(prev_cam, "center")
                    if exit_reg != "center":
                        boost += self.cross_cam_region_boost
            boost = min(self.cross_cam_max_boost, boost)
            eff_sc = min(1.0, app_sim + boost)
            if eff_sc < self.cross_cam_sim_thresh:
                return False, -1.0, 0.0, prev_cam, dt_transit
            return True, eff_sc, boost, prev_cam, dt_transit

    def update_motion_context(
        self,
        camera_id: str,
        results: Sequence[TrackMotionResult],
        timestamp_s: float,
    ) -> None:
        with self._lock:
            for r in results:
                entry = self._gallery.get(r.track_id)
                if entry is None:
                    continue
                entry.last_region_by_cam[camera_id] = r.region
                entry.last_speed_by_cam[camera_id] = r.speed_px_s
                entry.is_moving_by_cam[camera_id] = r.state == "MOVING"
                if r.state == "MOVING":
                    entry.ever_moved = True
                    entry.last_moving_ts_by_cam[camera_id] = float(timestamp_s)
                    entry.last_moving_region_by_cam[camera_id] = r.region
                    if r.direction_cardinal:
                        entry.last_direction_by_cam[camera_id] = r.direction_cardinal
                        entry.last_moving_dir_by_cam[camera_id] = r.direction_cardinal
                elif r.just_stopped_moving:
                    entry.last_direction_by_cam[camera_id] = None
                for visit in reversed(entry.camera_visits[-8:]):
                    if visit["camera_id"] == camera_id:
                        visit["last_ts"] = max(visit["last_ts"], round(float(timestamp_s), 3))
                        visit["last_region"] = r.region
                        if entry.last_direction_by_cam.get(camera_id) is not None:
                            visit["last_direction"] = entry.last_direction_by_cam[camera_id]
                        break

    def record_handoff(
        self,
        entry: _ReIDGalleryEntry,
        from_cam: str,
        to_cam: str,
        timestamp_s: float,
        transit_s: float,
        raw_sim: float,
        context_boost: float,
        is_overlap: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if from_cam != to_cam and raw_sim >= 0.63:
                self._learned_transitions[(from_cam, to_cam)] += 1
            ho = {
                "track_id": entry.track_id,
                "from_camera_id": from_cam,
                "to_camera_id": to_cam,
                "timestamp_s": round(float(timestamp_s), 3),
                "transit_s": round(float(transit_s), 3),
                "exit_region": entry.last_region_by_cam.get(from_cam) or entry.last_moving_region_by_cam.get(from_cam),
                "exit_direction": entry.last_direction_by_cam.get(from_cam) or entry.last_moving_dir_by_cam.get(from_cam),
                "raw_sim": round(float(raw_sim), 4),
                "context_boost": round(float(context_boost), 4),
                "effective_score": round(min(1.0, float(raw_sim) + float(context_boost)), 4),
                "overlap": bool(is_overlap),
            }
            self.handoff_events.append(ho)
            entry.record_visit(
                to_cam,
                timestamp_s,
                from_camera_id=from_cam,
                transit_s=transit_s,
                raw_sim=raw_sim,
                context_boost=context_boost,
            )
            return dict(ho)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "total_global_ids": self._next_id - 1,
                "gallery_size": len(self._gallery),
                "handoff_count": len(self.handoff_events),
                "handoff_events": [dict(e) for e in self.handoff_events],
                "learned_transitions": {
                    f"{fc}->{tc}": cnt for (fc, tc), cnt in sorted(self._learned_transitions.items())
                },
                "person_journeys": {
                    str(gid): [dict(v) for v in e.camera_visits]
                    for gid, e in sorted(self._gallery.items())
                    if e.camera_visits
                },
            }


class PersonReIDEmbedder:
    """Extracts flip-invariant L2-normalized person embeddings via pure-PyTorch OSNet (CUDA/CPU), ONNX, or HSV+LAB fallback."""

    _MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
    _STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)

    def __init__(self, reid_cfg: Optional[dict[str, Any]] = None, device: Optional[str] = None) -> None:
        cfg = reid_cfg or {}
        self.min_crop_w = int(cfg.get("min_crop_w", 24))
        self.min_crop_h = int(cfg.get("min_crop_h", 40))
        req_dev = str(device or cfg.get("device", "auto")).lower()
        if req_dev == "auto":
            self.device = "cuda:0" if torch.cuda.is_available() else "cpu"
        else:
            self.device = req_dev
        self.backend = "hsv_lab_fallback"
        self._torch_model: Optional[_OSNet] = None
        self._mean_t: Optional[torch.Tensor] = None
        self._std_t: Optional[torch.Tensor] = None
        self._sess = None
        self._in_name = "input"
        self._fixed_batch: Optional[int] = None

        raw_path = str(cfg.get("model_path", "models/onnx/osnet_x1_0_msmt17.onnx")).strip()
        if raw_path:
            mpath = Path(raw_path)
            if not mpath.is_absolute():
                mpath = PROJECT_ROOT / mpath
            if mpath.is_file() and mpath.suffix.lower() in {".pth", ".pt"}:
                try:
                    arch = str(cfg.get("arch", "osnet_x0_25" if "x0_25" in mpath.name else "osnet_x1_0"))
                    ckpt = torch.load(str(mpath), map_location="cpu", weights_only=False)
                    sd = ckpt["state_dict"] if isinstance(ckpt, dict) and "state_dict" in ckpt else ckpt
                    sd = {k.replace("module.", ""): v for k, v in sd.items() if not k.startswith(("classifier.", "module.classifier."))}
                    model = _OSNet(arch=arch)
                    model.load_state_dict(sd, strict=True)
                    model.eval().to(self.device)
                    self._torch_model = model
                    self._mean_t = torch.tensor([0.485, 0.456, 0.406], device=self.device, dtype=torch.float32).view(1, 3, 1, 1)
                    self._std_t = torch.tensor([0.229, 0.224, 0.225], device=self.device, dtype=torch.float32).view(1, 3, 1, 1)
                    self.backend = "osnet_torch"
                except Exception as exc:
                    print(f"[Re-ID WARNING] Failed loading PyTorch OSNet from {mpath}: {exc}; falling back to hsv_lab_fallback")
                    self._torch_model = None
                    self.backend = "hsv_lab_fallback"
            elif mpath.is_file() and mpath.suffix.lower() == ".onnx":
                try:
                    import onnxruntime as ort

                    so = ort.SessionOptions()
                    so.intra_op_num_threads = 2
                    avail = ort.get_available_providers()
                    pref = str(cfg.get("provider", "auto"))
                    if pref.lower() == "auto":
                        if str(self.device).startswith("cuda") and "CUDAExecutionProvider" in avail:
                            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
                        else:
                            providers = ["CPUExecutionProvider"] if "CPUExecutionProvider" in avail else avail
                    elif pref in avail:
                        providers = [pref, "CPUExecutionProvider"] if (pref != "CPUExecutionProvider" and "CPUExecutionProvider" in avail) else [pref]
                    else:
                        providers = ["CPUExecutionProvider"] if "CPUExecutionProvider" in avail else avail
                    self._sess = ort.InferenceSession(str(mpath), sess_options=so, providers=providers)
                    inp = self._sess.get_inputs()[0]
                    self._in_name = inp.name
                    b_dim = inp.shape[0] if inp.shape else None
                    if isinstance(b_dim, int) and b_dim > 0:
                        self._fixed_batch = int(b_dim)
                    self.backend = "osnet_onnx"
                except Exception as exc:
                    print(f"[Re-ID WARNING] Failed loading ONNX OSNet from {mpath}: {exc}; falling back to hsv_lab_fallback")
                    self._sess = None
                    self.backend = "hsv_lab_fallback"
            elif "nonexistent" not in mpath.name:
                print(f"[Re-ID WARNING] Re-ID weights not found at {mpath}; falling back to hsv_lab_fallback")

    def close(self) -> None:
        self._torch_model = None
        self._mean_t = None
        self._std_t = None
        self._sess = None
        if str(self.device).startswith("cuda") and torch.cuda.is_available():
            torch.cuda.empty_cache()

    def extract(
        self,
        frame: np.ndarray,
        bboxes: Sequence[tuple[float, float, float, float]],
    ) -> list[Optional[np.ndarray]]:
        if frame is None or not bboxes:
            return [None] * len(bboxes)
        fh, fw = frame.shape[:2]
        out: list[Optional[np.ndarray]] = [None] * len(bboxes)
        valid_idx: list[int] = []
        valid_crops: list[np.ndarray] = []

        for idx, box in enumerate(bboxes):
            x1 = max(0, int(round(box[0])))
            y1 = max(0, int(round(box[1])))
            x2 = min(fw, int(round(box[2])))
            y2 = min(fh, int(round(box[3])))
            if (x2 - x1) < self.min_crop_w or (y2 - y1) < self.min_crop_h:
                continue
            crop = frame[y1:y2, x1:x2]
            if crop.size == 0:
                continue
            valid_idx.append(idx)
            valid_crops.append(crop)

        if not valid_crops:
            return out

        if self._torch_model is not None:
            with torch.no_grad():
                pairs: list[np.ndarray] = []
                for c in valid_crops:
                    rgb = cv2.cvtColor(cv2.resize(c, (128, 256), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
                    pairs.append(rgb)
                    pairs.append(np.ascontiguousarray(rgb[:, ::-1, :]))
                t = torch.from_numpy(np.stack(pairs)).permute(0, 3, 1, 2).to(self.device, dtype=torch.float32).div(255.0)
                assert self._mean_t is not None and self._std_t is not None
                t = (t - self._mean_t) / self._std_t
                raw_f = F.normalize(self._torch_model(t), dim=1).view(len(valid_crops), 2, -1).mean(dim=1)
                mat = F.normalize(raw_f, dim=1).detach().cpu().numpy().astype(np.float32)
            for pos, vec in zip(valid_idx, mat):
                out[pos] = vec
            return out

        if self._sess is not None:
            arrs = []
            for c in valid_crops:
                rgb = cv2.cvtColor(cv2.resize(c, (128, 256), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2RGB)
                arrs.append(np.transpose(rgb.astype(np.float32) / 255.0, (2, 0, 1)))
            x = (np.stack(arrs) - self._MEAN) / self._STD
            feats: list[np.ndarray] = []
            if self._fixed_batch is not None:
                bs = self._fixed_batch
                for s in range(0, len(x), bs):
                    chunk = x[s : s + bs]
                    n = len(chunk)
                    if n < bs:
                        chunk = np.concatenate([chunk, np.zeros((bs - n, 3, 256, 128), dtype=np.float32)], axis=0)
                    feats.append(self._sess.run(None, {self._in_name: chunk})[0][:n].astype(np.float32))
            else:
                feats.append(self._sess.run(None, {self._in_name: x})[0].astype(np.float32))
            mat = np.concatenate(feats, axis=0)
            mat /= np.maximum(1e-6, np.linalg.norm(mat, axis=1, keepdims=True))
            for pos, vec in zip(valid_idx, mat):
                out[pos] = vec
            return out

        for pos, crop in zip(valid_idx, valid_crops):
            rsz = cv2.resize(crop, (64, 128), interpolation=cv2.INTER_AREA)[:, 10:54]
            hsv = cv2.cvtColor(rsz, cv2.COLOR_BGR2HSV)
            lab = cv2.cvtColor(rsz, cv2.COLOR_BGR2LAB)
            strips: list[np.ndarray] = []
            for r0, r1 in ((0, 32), (32, 70), (70, 102), (102, 128)):
                hh = cv2.calcHist([hsv[r0:r1]], [0, 1], None, [12, 6], [0, 180, 0, 256]).flatten()
                lh = cv2.calcHist([lab[r0:r1]], [0, 1, 2], None, [6, 6, 6], [0, 256, 0, 256, 0, 256]).flatten()
                strips.append(hh / max(1e-6, float(np.linalg.norm(hh))))
                strips.append(lh / max(1e-6, float(np.linalg.norm(lh))))
            vec = np.concatenate(strips).astype(np.float32)
            vec /= max(1e-6, float(np.linalg.norm(vec)))
            out[pos] = vec
        return out


@dataclass
class _Track:
    track_id: int
    category: str
    class_id: int
    label: str
    kf: KalmanBoxFilter
    conf: float
    class_votes: Counter = field(default_factory=Counter)
    hits: int = 1
    age: int = 1
    time_since_update: int = 0
    time_since_update_s: float = 0.0
    confirmed: bool = False
    keypoints_xy: Optional[np.ndarray] = None
    keypoints_conf: Optional[np.ndarray] = None
    created_ts: float = 0.0
    det_bbox: Optional[tuple[float, float, float, float]] = None
    spawn_bbox: Optional[tuple[float, float, float, float]] = None
    prev_center: Optional[tuple[float, float]] = None
    prev_center_ts: float = -1e9
    ema_speed_px_s: float = 0.0
    max_disp_px: float = 0.0
    last_moving_local_ts: float = -1e9
    reid_matched: bool = False
    last_reid_enroll_ts: float = -1e9
    last_reid_enroll_bbox: Optional[tuple[float, float, float, float]] = None
    last_reid_recheck_ts: float = -1e9
    reid_recheck_until_ts: float = 0.0
    reid_pending_embs: list[tuple[np.ndarray, bool]] = field(default_factory=list)
    reid_pending_colors: list[np.ndarray] = field(default_factory=list)
    prev_camera_id: Optional[str] = None
    camera_handoff: Optional[str] = None
    last_overlap_recheck_ts: float = -1e9
    overlap_vote_gid: Optional[int] = None
    overlap_vote_count: int = 0

    def register_detection(self, det: Detection, min_hits: int, timestamp_s: float = 0.0) -> None:
        self.det_bbox = det.bbox
        self.kf.update(det.bbox)
        self.conf = det.conf
        self.class_votes[(det.class_id, det.label)] += 1
        (best_cid, best_lbl), _ = self.class_votes.most_common(1)[0]
        self.class_id = best_cid
        self.label = best_lbl
        self.hits += 1
        self.time_since_update = 0
        self.time_since_update_s = 0.0
        if self.hits >= min_hits:
            self.confirmed = True
        if det.keypoints_xy is not None:
            self.keypoints_xy = det.keypoints_xy
            self.keypoints_conf = det.keypoints_conf
        bx1, by1, bx2, by2 = self.kf.bbox
        cx, cy = 0.5 * (bx1 + bx2), 0.5 * (by1 + by2)
        bh = max(20.0, by2 - by1)
        if self.spawn_bbox is None:
            self.spawn_bbox = self.kf.bbox
        else:
            sx1, sy1, sx2, sy2 = self.spawn_bbox
            disp = math.hypot(cx - 0.5 * (sx1 + sx2), cy - 0.5 * (sy1 + sy2))
            if disp > self.max_disp_px:
                self.max_disp_px = disp
        if self.prev_center is not None and timestamp_s > self.prev_center_ts:
            dt_c = max(0.04, timestamp_s - self.prev_center_ts)
            inst_sp = math.hypot(cx - self.prev_center[0], cy - self.prev_center[1]) / dt_c
            self.ema_speed_px_s = inst_sp if self.ema_speed_px_s == 0.0 else (0.65 * self.ema_speed_px_s + 0.35 * inst_sp)
            if self.max_disp_px >= max(22.0, 0.22 * bh) and self.ema_speed_px_s >= max(24.0, 0.20 * bh):
                self.last_moving_local_ts = timestamp_s
        self.prev_center = (cx, cy)
        self.prev_center_ts = timestamp_s

    def is_locally_moving(self, timestamp_s: float, frame_h: int) -> bool:
        if (timestamp_s - self.last_moving_local_ts) <= 3.5:
            return True
        return self.max_disp_px >= max(26.0, 0.05 * frame_h) and self.ema_speed_px_s >= max(22.0, 0.04 * frame_h)

    @property
    def reid_bbox(self) -> tuple[float, float, float, float]:
        return self.det_bbox if (self.time_since_update == 0 and self.det_bbox is not None) else self.kf.bbox


class CameraTracker:
    """Per-camera category-gated Kalman + two-stage ByteTrack tracker (SciPy assignment)."""

    _INELIGIBLE = 1e6

    def __init__(
        self,
        tracker_cfg: dict[str, Any],
        human_conf: float = 0.30,
        vehicle_conf: float = 0.35,
        reid_cfg: Optional[dict[str, Any]] = None,
        reid_embedder: Optional[PersonReIDEmbedder] = None,
        camera_id: str = "cam_01",
        global_reid: Optional[GlobalReIDRegistry] = None,
    ) -> None:
        self.camera_id = str(camera_id)
        self.global_reid = global_reid
        self.track_high_thresh = float(tracker_cfg.get("track_high_thresh", 0.40))
        self.track_low_thresh = float(tracker_cfg.get("track_low_thresh", 0.15))
        self.new_track_thresh = float(tracker_cfg.get("new_track_thresh", 0.45))
        self.match_iou_thresh = float(tracker_cfg.get("match_iou_thresh", 0.20))
        self.stage2_iou_thresh = float(tracker_cfg.get("stage2_iou_thresh", 0.15))
        self.max_center_dist_ratio = float(tracker_cfg.get("max_center_dist_ratio", 1.75))
        self.human_max_center_dist_ratio = float(tracker_cfg.get("human_max_center_dist_ratio", 0.60))
        self.max_age_s = float(tracker_cfg.get("max_age_s", 2.0))
        self.min_hits = int(tracker_cfg.get("min_hits", 2))
        self.category_spawn_conf = {"human": float(human_conf), "vehicle": float(vehicle_conf)}

        rcfg = reid_cfg or {}
        if reid_embedder is None and bool(rcfg.get("enabled", False)):
            reid_embedder = PersonReIDEmbedder(rcfg)
        self.reid_embedder = reid_embedder
        self.reid_enabled = bool(rcfg.get("enabled", False)) and (self.reid_embedder is not None)
        self.reid_sim_thresh = float(rcfg.get("sim_thresh", 0.70))
        self.reid_local_sim_thresh = float(rcfg.get("local_sim_thresh", 0.56))
        self.reid_local_max_age_s = float(rcfg.get("local_max_age_s", 45.0))
        self.reid_seat_max_age_s = float(rcfg.get("seat_max_age_s", 600.0))
        self.reid_margin = float(rcfg.get("margin", 0.05))
        self.reid_gallery_ttl_s = float(rcfg.get("gallery_ttl_s", 14400.0))
        self.reid_max_gallery_ids = int(rcfg.get("max_gallery_ids", 200))
        self.reid_max_embeddings_per_id = int(rcfg.get("max_embeddings_per_id", 12))
        self.reid_recent_embeddings_per_id = int(rcfg.get("recent_embeddings_per_id", 6))
        self.reid_update_interval_s = float(rcfg.get("update_interval_s", 8.0))
        self.reid_move_update_interval_s = float(rcfg.get("move_update_interval_s", 0.4))
        self.reid_min_enroll_frames = int(rcfg.get("min_enroll_frames", 3))
        self.reid_min_enroll_conf = float(rcfg.get("min_enroll_conf", 0.45))
        self.reid_enroll_max_overlap_iou = float(rcfg.get("enroll_max_overlap_iou", 0.42))
        self.reid_recheck_window_s = float(rcfg.get("recheck_window_s", 5.0))
        self.reid_recheck_interval_s = float(rcfg.get("recheck_interval_s", 0.35))

        self._next_id = 1
        self._next_temp_id = -1
        self._tracks: list[_Track] = []
        self._reid_gallery: dict[int, _ReIDGalleryEntry] = (
            global_reid._gallery if global_reid is not None else {}
        )
        self.reid_matches = 0
        self.cross_cam_matches = 0
        self.last_id_remaps: dict[int, int] = {}
        self.last_handoffs: list[dict[str, Any]] = []
        self._last_ts: Optional[float] = None

    def _alloc_id(self) -> int:
        if self.global_reid is not None:
            return self.global_reid.allocate_id()
        gid = self._next_id
        self._next_id += 1
        return gid

    def _associate(
        self,
        tracks: list[_Track],
        dets: list[Detection],
        iou_thresh: float,
        allow_center_fallback: bool,
        max_center_dist_ratio: Optional[float] = None,
        max_coast_for_center: int = 999,
    ) -> tuple[list[tuple[int, int]], list[int], list[int]]:
        if not tracks or not dets:
            return [], list(range(len(tracks))), list(range(len(dets)))

        dist_limit = self.max_center_dist_ratio if max_center_dist_ratio is None else float(max_center_dist_ratio)
        t_boxes = np.array([t.kf.bbox for t in tracks], dtype=np.float32)
        d_boxes = np.array([d.bbox for d in dets], dtype=np.float32)
        iou_mat = _bbox_iou_matrix(t_boxes, d_boxes)

        cost = np.full((len(tracks), len(dets)), self._INELIGIBLE, dtype=np.float64)
        for i in range(len(tracks)):
            tx1, ty1, tx2, ty2 = t_boxes[i]
            tw, th = max(2.0, tx2 - tx1), max(2.0, ty2 - ty1)
            tcx, tcy = 0.5 * (tx1 + tx2), 0.5 * (ty1 + ty2)
            t_area = tw * th
            for j in range(len(dets)):
                iou = float(iou_mat[i, j])
                if iou >= iou_thresh:
                    cost[i, j] = 1.0 - iou
                elif allow_center_fallback and tracks[i].time_since_update <= max_coast_for_center:
                    dx1, dy1, dx2, dy2 = d_boxes[j]
                    dw, dh = max(2.0, dx2 - dx1), max(2.0, dy2 - dy1)
                    dcx, dcy = 0.5 * (dx1 + dx2), 0.5 * (dy1 + dy2)
                    area_ratio = (dw * dh) / max(1.0, t_area)
                    if 0.45 <= area_ratio <= 2.2:
                        scale = max(20.0, tw, th, dw, dh)
                        dist_ratio = math.hypot(tcx - dcx, tcy - dcy) / scale
                        if dist_ratio <= dist_limit:
                            cost[i, j] = 1.0 + 0.5 * dist_ratio

        row_ind, col_ind = linear_sum_assignment(cost)
        matched: list[tuple[int, int]] = []
        matched_t: set[int] = set()
        matched_d: set[int] = set()
        for r, c in zip(row_ind, col_ind):
            if cost[r, c] < 1e5:
                matched.append((int(r), int(c)))
                matched_t.add(int(r))
                matched_d.add(int(c))

        unmatched_t = [i for i in range(len(tracks)) if i not in matched_t]
        unmatched_d = [j for j in range(len(dets)) if j not in matched_d]
        return matched, unmatched_t, unmatched_d

    def _update_category(
        self,
        category: str,
        cat_tracks: list[_Track],
        cat_dets: list[Detection],
        max_center_dist_ratio: float,
        max_coast_for_center: int,
        timestamp_s: float,
    ) -> list[_Track]:
        high_dets = [d for d in cat_dets if d.conf >= self.track_high_thresh]
        low_dets = [d for d in cat_dets if self.track_low_thresh <= d.conf < self.track_high_thresh]

        m1, unm_t_idx, unm_high_idx = self._associate(
            cat_tracks,
            high_dets,
            self.match_iou_thresh,
            allow_center_fallback=True,
            max_center_dist_ratio=max_center_dist_ratio,
            max_coast_for_center=max_coast_for_center,
        )
        for ti, di in m1:
            cat_tracks[ti].register_detection(high_dets[di], self.min_hits, timestamp_s)

        rem_confirmed_idx = [i for i in unm_t_idx if cat_tracks[i].confirmed]
        rem_tentative_idx = [i for i in unm_t_idx if not cat_tracks[i].confirmed]
        rem_confirmed = [cat_tracks[i] for i in rem_confirmed_idx]
        m2, unm_conf_sub_idx, _ = self._associate(
            rem_confirmed, low_dets, self.stage2_iou_thresh, allow_center_fallback=False
        )
        for sub_i, di in m2:
            rem_confirmed[sub_i].register_detection(low_dets[di], self.min_hits, timestamp_s)

        still_unmatched_tracks = [rem_confirmed[sub_i] for sub_i in unm_conf_sub_idx] + [
            cat_tracks[i] for i in rem_tentative_idx
        ]

        surviving: list[_Track] = [cat_tracks[ti] for ti, _ in m1] + [
            rem_confirmed[sub_i] for sub_i, _ in m2
        ]
        for t in still_unmatched_tracks:
            if t.confirmed and t.time_since_update_s <= self.max_age_s:
                surviving.append(t)

        spawn_floor = max(self.new_track_thresh, self.category_spawn_conf.get(category, 0.30))
        for di in unm_high_idx:
            det = high_dets[di]
            if det.conf < spawn_floor:
                continue
            bx1, by1, bx2, by2 = det.bbox
            new_trk = _Track(
                track_id=self._next_temp_id,
                category=category,
                class_id=det.class_id,
                label=det.label,
                kf=KalmanBoxFilter(det.bbox),
                conf=det.conf,
                class_votes=Counter({(det.class_id, det.label): 1}),
                confirmed=(self.min_hits <= 1),
                keypoints_xy=det.keypoints_xy,
                keypoints_conf=det.keypoints_conf,
                created_ts=timestamp_s,
                det_bbox=det.bbox,
                spawn_bbox=det.bbox,
                prev_center=(0.5 * (bx1 + bx2), 0.5 * (by1 + by2)),
                prev_center_ts=timestamp_s,
            )
            self._next_temp_id -= 1
            surviving.append(new_trk)

        return surviving

    @staticmethod
    def _is_border_clipped(
        bbox: tuple[float, float, float, float],
        frame_shape: tuple[int, ...],
        margin: int = 4,
    ) -> bool:
        fh, fw = int(frame_shape[0]), int(frame_shape[1])
        x1, y1, x2, y2 = bbox
        return x1 <= margin or y1 <= margin or x2 >= (fw - margin) or y2 >= (fh - margin)

    @classmethod
    def _is_usable_reid_crop(
        cls,
        bbox: tuple[float, float, float, float],
        frame_shape: tuple[int, ...],
        margin: int = 4,
    ) -> bool:
        """Clean crop check for gallery enrollment: unclipped upright crops or tall full-height walkers."""
        fh, fw = int(frame_shape[0]), int(frame_shape[1])
        x1, y1, x2, y2 = bbox
        w = max(1.0, x2 - x1)
        h = max(1.0, y2 - y1)
        ar = h / w
        if ar < 0.72:
            return False
        if not cls._is_border_clipped(bbox, frame_shape, margin=margin):
            return True
        horiz_ok = x1 > margin and x2 < (fw - margin)
        return horiz_ok and ar >= 1.55 and h >= 0.45 * fh

    @classmethod
    def _is_query_usable_crop(
        cls,
        bbox: tuple[float, float, float, float],
        frame_shape: tuple[int, ...],
        margin: int = 4,
    ) -> bool:
        """Allow upright back-aisle walkers touching top/bottom border (h >= 0.22*fh, ar >= 1.48) to query immediately."""
        if cls._is_usable_reid_crop(bbox, frame_shape, margin=margin):
            return True
        fh, fw = int(frame_shape[0]), int(frame_shape[1])
        x1, y1, x2, y2 = bbox
        w = max(1.0, x2 - x1)
        h = max(1.0, y2 - y1)
        ar = h / w
        horiz_ok = x1 > margin and x2 < (fw - margin)
        return horiz_ok and ar >= 1.48 and h >= max(68.0, 0.22 * fh)

    @classmethod
    def _is_cross_cam_capable(
        cls,
        bbox: tuple[float, float, float, float],
        frame_shape: tuple[int, ...],
    ) -> bool:
        """Allow clearly visible seated & standing people (matching working 2-cam behavior) while rejecting tiny noisy dots."""
        if not cls._is_query_usable_crop(bbox, frame_shape):
            return False
        fh = int(frame_shape[0])
        x1, y1, x2, y2 = bbox
        w = max(1.0, x2 - x1)
        h = max(1.0, y2 - y1)
        return w >= 32.0 and h >= max(56.0, 0.11 * fh) and (h / w) >= 0.85

    @staticmethod
    def _moved_or_scaled(
        cur: tuple[float, float, float, float],
        prev: Optional[tuple[float, float, float, float]],
    ) -> bool:
        if prev is None:
            return True
        cx1, cy1, cx2, cy2 = cur
        px1, py1, px2, py2 = prev
        cw, ch = max(2.0, cx2 - cx1), max(2.0, cy2 - cy1)
        pw, ph = max(2.0, px2 - px1), max(2.0, py2 - py1)
        scale = max(20.0, cw, ch, pw, ph)
        dist = math.hypot(0.5 * (cx1 + cx2) - 0.5 * (px1 + px2), 0.5 * (cy1 + cy2) - 0.5 * (py1 + py2))
        if dist >= 0.28 * scale:
            return True
        return abs(ch - ph) / max(2.0, ph) >= 0.18

    def _run_human_reid(self, frame: np.ndarray, timestamp_s: float) -> None:
        """Match returning/cross-camera people with flip-OSNet + color veto + motion-parity guards."""
        if self.reid_embedder is None:
            return

        fh_img = int(frame.shape[0])
        if self.global_reid is not None:
            pending_remaps = self.global_reid.pop_pending_remaps(self.camera_id)
            if pending_remaps:
                held_ids = {t.track_id for t in self._tracks if t.confirmed and t.track_id > 0}
                for trk in self._tracks:
                    if trk.confirmed and trk.track_id in pending_remaps:
                        old_gid = trk.track_id
                        new_gid = pending_remaps[old_gid]
                        if new_gid != old_gid and new_gid not in held_ids:
                            held_ids.discard(old_gid)
                            held_ids.add(new_gid)
                            trk.track_id = new_gid
                            trk.reid_matched = True
                            trk.overlap_vote_gid = None
                            trk.overlap_vote_count = 0
                            self.last_id_remaps[old_gid] = new_gid
                            self.reid_matches += 1
                            self.cross_cam_matches += 1
                            dst_ent = self._reid_gallery.get(new_gid)
                            if dst_ent is not None:
                                other_c = [c for c in dst_ent.last_seen_by_cam if c != self.camera_id]
                                if other_c and trk.prev_camera_id is None:
                                    p_cam = max(other_c, key=lambda c: dst_ent.last_seen_by_cam.get(c, -1e9))
                                    trk.prev_camera_id = p_cam
                                    trk.camera_handoff = f"{p_cam}<->{self.camera_id} (overlap)"

        active_humans = [t for t in self._tracks if t.category == "human" and t.time_since_update == 0]
        active_confirmed_ids = {t.track_id for t in self._tracks if t.confirmed and t.track_id > 0}

        clean_mask: dict[int, bool] = {}
        usable_mask: dict[int, bool] = {
            id(t): self._is_usable_reid_crop(t.reid_bbox, frame.shape) for t in active_humans
        }
        query_usable_mask: dict[int, bool] = {
            id(t): self._is_query_usable_crop(t.reid_bbox, frame.shape) for t in active_humans
        }
        cross_cap_mask: dict[int, bool] = {
            id(t): self._is_cross_cam_capable(t.reid_bbox, frame.shape) for t in active_humans
        }
        if len(active_humans) >= 2:
            boxes = np.array([t.reid_bbox for t in active_humans], dtype=np.float32)
            iou_m = _bbox_iou_matrix(boxes, boxes)
            np.fill_diagonal(iou_m, 0.0)
            for idx, trk in enumerate(active_humans):
                clean_mask[id(trk)] = (trk.conf >= self.reid_min_enroll_conf) and (
                    float(iou_m[idx].max()) < self.reid_enroll_max_overlap_iou
                )
        elif active_humans:
            trk = active_humans[0]
            clean_mask[id(trk)] = trk.conf >= self.reid_min_enroll_conf

        # Sync live local motion state to shared gallery BEFORE cross-camera queries run
        if self.global_reid is not None:
            with self.global_reid._lock:
                for t in active_humans:
                    if t.confirmed and t.track_id > 0:
                        ent = self._reid_gallery.get(t.track_id)
                        if ent is not None and t.is_locally_moving(timestamp_s, fh_img):
                            ent.ever_moved = True
                            ent.is_moving_by_cam[self.camera_id] = True
                            ent.last_moving_ts_by_cam[self.camera_id] = timestamp_s

        need_crop_tracks: list[_Track] = []
        seen_ptr: set[int] = set()

        def _queue_crop(t: _Track) -> None:
            if id(t) not in seen_ptr:
                seen_ptr.add(id(t))
                need_crop_tracks.append(t)

        tentative_pending = [
            t
            for t in active_humans
            if (not t.confirmed)
            and t.conf >= self.reid_min_enroll_conf
            and query_usable_mask.get(id(t), False)
            and len(t.reid_pending_embs) < 4
        ]
        newly_confirmed = [t for t in self._tracks if t.category == "human" and t.confirmed and t.track_id < 0]
        newly_confirmed_usable = [
            t
            for t in newly_confirmed
            if query_usable_mask.get(id(t), False) or any(unc for _, unc in t.reid_pending_embs)
        ]
        grace_queries = [
            t
            for t in active_humans
            if t.confirmed
            and t.track_id > 0
            and (not t.reid_matched)
            and query_usable_mask.get(id(t), False)
            and timestamp_s <= t.reid_recheck_until_ts
            and (t.last_reid_recheck_ts < 0.0 or (timestamp_s - t.last_reid_recheck_ts) >= self.reid_recheck_interval_s)
        ]
        overlap_query_ptrs: set[int] = set()
        overlap_queries: list[_Track] = []
        if (
            self.global_reid is not None
            and self.global_reid.cross_cam_enabled
            and (
                self.global_reid.has_overlap_partner(self.camera_id)
                or len(self._reid_gallery) > len(active_confirmed_ids)
            )
        ):
            recheck_gap = self.global_reid.cross_cam_overlap_recheck_interval_s
            grace_ptrs = {id(t) for t in grace_queries}
            for t in active_humans:
                if not (
                    t.confirmed
                    and t.track_id > 0
                    and t.hits >= self.reid_min_enroll_frames
                    and id(t) not in grace_ptrs
                    and clean_mask.get(id(t), False)
                    and cross_cap_mask.get(id(t), False)
                ):
                    continue
                t_age_s = max(0.0, timestamp_s - t.created_ts)
                t_mov = t.is_locally_moving(timestamp_s, fh_img)
                if self.global_reid.cross_cam_moving_only:
                    g_t_cur = self._reid_gallery.get(t.track_id)
                    if g_t_cur is not None and g_t_cur.is_moving_by_cam.get(self.camera_id, False):
                        t_mov = True
                    if not t_mov:
                        continue
                    eff_gap = recheck_gap
                elif t_mov or t_age_s < 6.0 or t.overlap_vote_count > 0:
                    eff_gap = recheck_gap
                elif t.prev_camera_id is not None or self.global_reid.is_active_elsewhere(t.track_id, self.camera_id):
                    eff_gap = max(recheck_gap, 2.5)
                else:
                    eff_gap = max(recheck_gap, 1.5)
                if t.last_overlap_recheck_ts >= 0.0 and (timestamp_s - t.last_overlap_recheck_ts) < eff_gap:
                    continue
                if (
                    self.global_reid.has_unmerged_lower_overlap_candidate(self.camera_id, t.track_id)
                    or (
                        t.prev_camera_id is None
                        and (not self.global_reid.is_active_elsewhere(t.track_id, self.camera_id))
                        and any(
                            gid < t.track_id
                            and gid not in active_confirmed_ids
                            and ent.last_camera_id != self.camera_id
                            and ent.ever_full_body
                            for gid, ent in self._reid_gallery.items()
                        )
                    )
                ):
                    overlap_queries.append(t)
                    overlap_query_ptrs.add(id(t))
        for t in tentative_pending + grace_queries + overlap_queries:
            _queue_crop(t)
        for t in newly_confirmed_usable:
            if query_usable_mask.get(id(t), False):
                _queue_crop(t)

        due_enroll: list[_Track] = []
        for t in active_humans:
            if not (t.confirmed and t.track_id > 0 and clean_mask.get(id(t), False) and usable_mask.get(id(t), False)):
                continue
            has_entry = t.track_id in self._reid_gallery
            dt_enr = timestamp_s - t.last_reid_enroll_ts
            moved = self._moved_or_scaled(t.reid_bbox, t.last_reid_enroll_bbox)
            if (not has_entry) or (moved and dt_enr >= self.reid_move_update_interval_s) or (dt_enr >= self.reid_update_interval_s):
                due_enroll.append(t)
                _queue_crop(t)

        crop_embs: dict[int, Optional[np.ndarray]] = {}
        crop_colors: dict[int, Optional[np.ndarray]] = {}
        if need_crop_tracks:
            extracted = self.reid_embedder.extract(frame, [t.reid_bbox for t in need_crop_tracks])
            for t, emb in zip(need_crop_tracks, extracted):
                crop_embs[id(t)] = emb
                crop_colors[id(t)] = _extract_torso_color_descriptor(frame, t.reid_bbox) if emb is not None else None

        for t in tentative_pending:
            emb = crop_embs.get(id(t))
            if emb is not None:
                t.reid_pending_embs.append((emb, True))
                col = crop_colors.get(id(t))
                if col is not None:
                    t.reid_pending_colors.append(col)

        query_tracks = sorted(newly_confirmed_usable, key=lambda t: abs(t.track_id)) + grace_queries + overlap_queries
        queried_ids: set[int] = set()
        present_ids = {t.track_id for t in active_humans if t.confirmed and t.track_id > 0}
        due_set = {id(t) for t in due_enroll}
        lock_ctx = self.global_reid._lock if self.global_reid is not None else contextlib.nullcontext()
        with lock_ctx:
            for t in due_enroll:
                if not (t.confirmed and t.track_id > 0):
                    continue
                emb = crop_embs.get(id(t))
                col = crop_colors.get(id(t))
                if emb is None:
                    continue
                bx1, by1, bx2, by2 = t.reid_bbox
                b_ar = max(1.0, by2 - by1) / max(1.0, bx2 - bx1)
                entry_pre = self._reid_gallery.get(t.track_id)
                if entry_pre is not None:
                    entry_pre.update_cam_emb(self.camera_id, emb)
                    entry_pre.max_aspect_ratio = max(entry_pre.max_aspect_ratio, b_ar)
                    if cross_cap_mask.get(id(t), False):
                        entry_pre.ever_full_body = True
                    if t.is_locally_moving(timestamp_s, fh_img):
                        entry_pre.ever_moved = True
                        entry_pre.is_moving_by_cam[self.camera_id] = True
                        entry_pre.last_moving_ts_by_cam[self.camera_id] = timestamp_s
                    entry_pre.add_embedding(
                        emb,
                        self.reid_max_embeddings_per_id,
                        self.reid_recent_embeddings_per_id,
                        color_emb=col,
                        min_proto_sim=0.55,
                    )
                    t.last_reid_enroll_ts = timestamp_s
                    t.last_reid_enroll_bbox = t.reid_bbox
                    due_set.discard(id(t))
            if query_tracks:
                cand_entries = []
                for gid, entry in sorted(self._reid_gallery.items()):
                    if gid in active_confirmed_ids:
                        continue
                    if (timestamp_s - entry.last_seen_ts) > self.reid_gallery_ttl_s:
                        continue
                    if entry.seen_frames < self.reid_min_enroll_frames or len(entry.embeddings) == 0:
                        continue
                    if self.global_reid is not None:
                        active_cams = self.global_reid.is_active_elsewhere(gid, self.camera_id)
                        if active_cams and not any(self.global_reid.allow_overlap_between(oc, self.camera_id) for oc in active_cams):
                            continue
                    cand_entries.append(entry)

                query_vecs: list[tuple[_Track, np.ndarray, Optional[np.ndarray], Optional[np.ndarray]]] = []
                for q in query_tracks:
                    queried_ids.add(id(q))
                    is_oq = id(q) in overlap_query_ptrs
                    if is_oq:
                        q.last_overlap_recheck_ts = timestamp_s
                    elif q.track_id > 0:
                        q.last_reid_recheck_ts = timestamp_s
                    cur_emb = crop_embs.get(id(q)) if query_usable_mask.get(id(q), False) else None
                    cur_col = crop_colors.get(id(q)) if query_usable_mask.get(id(q), False) else None
                    if not is_oq and cur_emb is not None:
                        q.reid_pending_embs.append((cur_emb, True))
                        if len(q.reid_pending_embs) > 4:
                            q.reid_pending_embs = q.reid_pending_embs[-4:]
                        if cur_col is not None:
                            q.reid_pending_colors.append(cur_col)
                            if len(q.reid_pending_colors) > 4:
                                q.reid_pending_colors = q.reid_pending_colors[-4:]
                    use_vecs = [e for e, unc in q.reid_pending_embs if unc] if not is_oq else []
                    q_col_vec: Optional[np.ndarray] = cur_col
                    if q_col_vec is None and not is_oq and q.reid_pending_colors:
                        mc = np.mean(np.stack(q.reid_pending_colors), axis=0).astype(np.float32)
                        mc /= max(1e-6, float(np.linalg.norm(mc)))
                        q_col_vec = mc
                    elif q_col_vec is None and is_oq:
                        g_qc = self._reid_gallery.get(q.track_id)
                        if g_qc is not None and g_qc.color_embs:
                            q_col_vec = g_qc.color_embs[-1]
                    if use_vecs:
                        qv = np.mean(np.stack(use_vecs), axis=0).astype(np.float32)
                        qv /= max(1e-6, float(np.linalg.norm(qv)))
                        query_vecs.append((q, qv, cur_emb, q_col_vec))
                    elif is_oq:
                        g_q = self._reid_gallery.get(q.track_id)
                        vecs_q = ([cur_emb] if cur_emb is not None else []) + ([g_q.mean_emb] if g_q is not None else [])
                        if vecs_q:
                            qv = np.mean(np.stack(vecs_q), axis=0).astype(np.float32)
                            qv /= max(1e-6, float(np.linalg.norm(qv)))
                            query_vecs.append((q, qv, cur_emb, q_col_vec))

                peer_vecs_in_cam: dict[int, tuple[int, list[np.ndarray]]] = {}
                for q_t, qv, ce, _ in query_vecs:
                    pvs: list[np.ndarray] = [qv] + ([ce] if ce is not None else [])
                    g_t = self._reid_gallery.get(q_t.track_id) if q_t.track_id > 0 else None
                    if g_t is not None:
                        pvs.append(g_t.mean_emb)
                        pvs.extend(list(g_t.recent_embs)[-2:])
                    peer_vecs_in_cam[id(q_t)] = (q_t.track_id, pvs)
                for t in active_humans:
                    if t.confirmed and t.track_id > 0 and id(t) not in peer_vecs_in_cam:
                        pvs = []
                        ce = crop_embs.get(id(t))
                        if ce is not None:
                            pvs.append(ce)
                        g_t = self._reid_gallery.get(t.track_id)
                        if g_t is not None:
                            pvs.append(g_t.mean_emb)
                            pvs.extend(list(g_t.recent_embs)[-2:])
                        if pvs:
                            peer_vecs_in_cam[id(t)] = (t.track_id, pvs)

                if query_vecs and cand_entries:
                    cost = np.full((len(query_vecs), len(cand_entries)), self._INELIGIBLE, dtype=np.float64)
                    cand_meta: dict[tuple[int, int], tuple[bool, Optional[str], float, float, float, bool, float, float]] = {}
                    for qi, (q_trk, mean_vec, cur_emb, q_col) in enumerate(query_vecs):
                        qx1, qy1, qx2, qy2 = q_trk.reid_bbox
                        qw, qh = max(2.0, qx2 - qx1), max(2.0, qy2 - qy1)
                        q_ar = qh / qw
                        qcx, qcy = 0.5 * (qx1 + qx2), 0.5 * (qy1 + qy2)
                        q_cross_ok = cross_cap_mask.get(id(q_trk), self._is_cross_cam_capable(q_trk.reid_bbox, frame.shape))
                        q_moving = q_trk.is_locally_moving(timestamp_s, fh_img)
                        q_age_s = max(0.0, timestamp_s - q_trk.created_ts)
                        is_overlap_only = id(q_trk) in overlap_query_ptrs
                        g_q = self._reid_gallery.get(q_trk.track_id) if q_trk.track_id > 0 else None
                        if g_q is not None and g_q.is_moving_by_cam.get(self.camera_id, False):
                            q_moving = True
                        eval_list: list[tuple[bool, float, float, bool, Optional[str], float, float, bool]] = []
                        other_cam_raw_sims: list[tuple[int, frozenset[str], float]] = []
                        if (
                            is_overlap_only
                            and g_q is not None
                            and cur_emb is not None
                            and clean_mask.get(id(q_trk), False)
                            and usable_mask.get(id(q_trk), False)
                        ):
                            g_q.update_cam_emb(self.camera_id, cur_emb)
                        q_stable_vec = (
                            g_q.cam_mean_emb[self.camera_id]
                            if (g_q is not None and self.camera_id in g_q.cam_mean_emb)
                            else mean_vec
                        )
                        for ci, entry in enumerate(cand_entries):
                            if (
                                q_trk.track_id > 0
                                and self.global_reid is not None
                                and self.global_reid.have_coexisted(q_trk.track_id, entry.track_id)
                            ):
                                eval_list.append((False, -1.0, 1.0, False, entry.last_camera_id, 0.0, 0.0, False))
                                continue

                            other_active = (
                                self.global_reid.is_active_elsewhere(entry.track_id, self.camera_id)
                                if self.global_reid is not None
                                else []
                            )
                            l_ts = entry.last_seen_by_cam.get(self.camera_id)
                            is_local_cand = False
                            if l_ts is not None and not is_overlap_only:
                                dt_loc = timestamp_s - l_ts
                                was_seat_static = not entry.is_moving_by_cam.get(self.camera_id, False)
                                max_loc_age = self.reid_seat_max_age_s if was_seat_static else self.reid_local_max_age_s
                                if dt_loc <= max_loc_age:
                                    lx1, ly1, lx2, ly2 = entry.last_bbox_by_cam.get(self.camera_id, entry.last_bbox)
                                    lw, lh = max(2.0, lx2 - lx1), max(2.0, ly2 - ly1)
                                    scale = max(65.0 if was_seat_static else 20.0, qw, qh, lw, lh)
                                    dist_r = math.hypot(qcx - 0.5 * (lx1 + lx2), qcy - 0.5 * (ly1 + ly2)) / scale
                                    dist_lim = 0.75 if dt_loc > self.reid_local_max_age_s else 0.85
                                    if not other_active:
                                        is_local_cand = dist_r <= dist_lim
                                    elif (
                                        was_seat_static
                                        and (not q_moving)
                                        and dist_r <= 0.55
                                        and self.global_reid is not None
                                        and all(self.global_reid.allow_overlap_between(oc, self.camera_id) for oc in other_active)
                                    ):
                                        # Clean same-seat recovery when validly shared with an overlapping camera (prevents fake handoff spam)
                                        is_local_cand = True

                            if is_local_cand and not is_overlap_only:
                                raw_sim = entry.match_score(mean_vec)
                                if cur_emb is not None:
                                    raw_sim = max(raw_sim, entry.match_score(cur_emb))
                                eval_list.append((True, raw_sim, self.reid_local_sim_thresh, True, self.camera_id, 0.0, 0.0, False))
                                cand_meta[(qi, ci)] = (False, self.camera_id, 0.0, raw_sim, 0.0, False, raw_sim, raw_sim)
                                continue

                            is_cross = (
                                self.global_reid is not None
                                and (entry.last_camera_id != self.camera_id or bool(other_active))
                            )
                            if is_cross:
                                assert self.global_reid is not None
                                is_overlap = bool(other_active)
                                if is_overlap:
                                    # Compare strictly against OTHER active cameras' per-camera EMA (zero self-echo & zero 18-proto cherry-picking!)
                                    ov_sims: list[float] = []
                                    for oc in other_active:
                                        c_ema = entry.cam_mean_emb.get(oc)
                                        c_live = entry.live_emb_by_cam.get(oc)
                                        if c_ema is not None:
                                            s_ema = float(np.dot(q_stable_vec, c_ema))
                                            if q_moving:
                                                s_ema = max(s_ema, float(np.dot(mean_vec, c_ema)))
                                                if c_live is not None:
                                                    s_live = float(np.dot(mean_vec, c_live))
                                                    ov_sims.append(0.75 * s_ema + 0.25 * max(s_ema, s_live))
                                                else:
                                                    ov_sims.append(s_ema)
                                            else:
                                                ov_sims.append(s_ema)
                                        elif c_live is not None:
                                            ov_sims.append(float(np.dot(q_stable_vec, c_live)))
                                    raw_sim = max(ov_sims) if ov_sims else entry.match_score(q_stable_vec)
                                else:
                                    raw_sim = entry.match_score(mean_vec)
                                    if cur_emb is not None:
                                        raw_sim = max(raw_sim, entry.match_score(cur_emb))
                                oc_set = frozenset(other_active) if other_active else frozenset((entry.last_camera_id,))
                                other_cam_raw_sims.append((ci, oc_set, raw_sim))
                                # Cross-camera gate: block tiny monitor heads & noisy back-row dots
                                if (not self.global_reid.cross_cam_enabled) or (not q_cross_ok):
                                    eval_list.append((False, -1.0, 1.0, False, entry.last_camera_id, 0.0, 0.0, is_overlap))
                                    continue

                                if is_overlap_only and (not is_overlap) and (
                                    q_trk.prev_camera_id is not None
                                    or entry.track_id >= q_trk.track_id
                                    or bool(self.global_reid.is_active_elsewhere(q_trk.track_id, self.camera_id))
                                ):
                                    eval_list.append((False, -1.0, 1.0, False, entry.last_camera_id, 0.0, 0.0, False))
                                    continue
                                if is_overlap and q_trk.track_id > 0 and entry.track_id >= q_trk.track_id:
                                    eval_list.append((False, -1.0, 1.0, False, entry.last_camera_id, 0.0, 0.0, True))
                                    continue
                                elig, eff_sc, boost, prev_cam, dt_tr = self.global_reid.score_cross_camera(
                                    entry,
                                    self.camera_id,
                                    timestamp_s,
                                    raw_sim,
                                    q_color=q_col,
                                    q_moving=q_moving,
                                    q_age_s=q_age_s,
                                    q_ar=q_ar,
                                    q_vec=q_stable_vec if is_overlap else mean_vec,
                                )
                                thresh = (
                                    self.global_reid.cross_cam_overlap_sim_thresh
                                    if is_overlap
                                    else self.global_reid.cross_cam_sim_thresh
                                )
                                eval_list.append((elig, eff_sc, thresh, False, prev_cam, dt_tr, boost, is_overlap))
                                cand_meta[(qi, ci)] = (True, prev_cam, dt_tr, raw_sim, boost, is_overlap, 0.0, 0.0)
                            else:
                                if is_overlap_only:
                                    eval_list.append((False, -1.0, 1.0, False, self.camera_id, 0.0, 0.0, False))
                                    continue
                                col_s = entry.color_score(q_col)
                                if col_s is not None and col_s < 0.50:
                                    eval_list.append((False, -1.0, 1.0, False, self.camera_id, 0.0, 0.0, False))
                                    continue
                                raw_sim = entry.match_score(mean_vec)
                                if cur_emb is not None:
                                    raw_sim = max(raw_sim, entry.match_score(cur_emb))
                                eval_list.append((True, raw_sim, self.reid_sim_thresh, False, self.camera_id, 0.0, 0.0, False))
                                cand_meta[(qi, ci)] = (False, self.camera_id, 0.0, raw_sim, 0.0, False, raw_sim, raw_sim)

                        for ci, (elig, eff_sc, thresh, is_loc, prev_cam, dt_tr, boost, is_overlap) in enumerate(eval_list):
                            if not elig or eff_sc < thresh:
                                continue
                            cand_ent = cand_entries[ci]
                            best_other_col = -1.0
                            cand_ov_vecs = (
                                [
                                    cand_ent.cam_mean_emb[oc]
                                    if oc in cand_ent.cam_mean_emb
                                    else cand_ent.live_emb_by_cam[oc]
                                    for oc in self.global_reid.is_active_elsewhere(cand_ent.track_id, self.camera_id)
                                    if oc in cand_ent.cam_mean_emb or oc in cand_ent.live_emb_by_cam
                                ]
                                if (is_overlap and self.global_reid is not None)
                                else []
                            )
                            for peer_ptr, (peer_gid, pvecs) in peer_vecs_in_cam.items():
                                if peer_ptr == id(q_trk) or peer_gid == cand_ent.track_id:
                                    continue
                                if cand_ov_vecs:
                                    g_peer = self._reid_gallery.get(peer_gid) if peer_gid > 0 else None
                                    p_stable = (
                                        g_peer.cam_mean_emb[self.camera_id]
                                        if (g_peer is not None and self.camera_id in g_peer.cam_mean_emb)
                                        else pvecs[0]
                                    )
                                    peer_sc = max(float(np.dot(p_stable, cv)) for cv in cand_ov_vecs)
                                else:
                                    peer_sc = max(cand_ent.match_score(pv) for pv in pvecs)
                                if peer_sc > best_other_col:
                                    best_other_col = peer_sc
                            col_margin = (eff_sc - best_other_col) if best_other_col >= 0.0 else eff_sc

                            if is_overlap:
                                assert self.global_reid is not None
                                cand_active_cams = frozenset(self.global_reid.is_active_elsewhere(cand_ent.track_id, self.camera_id))
                                # Per-camera row_margin: ONLY compare against OTHER tracks co-present in the SAME source camera(s)!
                                # Prevents unmerged copies of the SAME person in a 3rd/4th camera from canceling each other out!
                                best_other_row = max(
                                    (rs for oci, o_cams, rs in other_cam_raw_sims if oci != ci and bool(cand_active_cams & o_cams)),
                                    default=-1.0,
                                )
                                row_margin = (eff_sc - best_other_row) if best_other_row >= 0.0 else eff_sc
                                if row_margin < self.global_reid.cross_cam_overlap_margin:
                                    continue
                                if col_margin < self.global_reid.cross_cam_overlap_margin:
                                    continue
                                cand_meta[(qi, ci)] = (True, prev_cam, dt_tr, cand_meta[(qi, ci)][3], boost, True, row_margin, col_margin)
                            else:
                                if (not is_loc) and col_margin < 0.04:
                                    continue
                                # Same-source-camera competitor margin: prevents 2 unmerged gallery copies from different cameras canceling a handoff!
                                same_cam_others = [
                                    e[1]
                                    for oci, e in enumerate(eval_list)
                                    if oci != ci and e[0] and (e[4] == prev_cam)
                                ]
                                if (not is_loc) and same_cam_others:
                                    second_best = max(same_cam_others)
                                    if (eff_sc - second_best) < self.reid_margin:
                                        continue
                            cost[qi, ci] = 1.0 - eff_sc

                    r_ind, c_ind = linear_sum_assignment(cost)
                    matched_overlap_ptrs: set[int] = set()
                    for r, c in zip(r_ind, c_ind):
                        if cost[r, c] >= 1e5:
                            continue
                        q_trk, mean_vec, cur_emb, q_col = query_vecs[r]
                        entry = cand_entries[c]
                        is_cross, prev_cam, dt_tr, raw_sim, boost, is_overlap, row_margin, col_margin = cand_meta[(r, c)]
                        old_id = q_trk.track_id
                        gid = entry.track_id
                        if gid in active_confirmed_ids:
                            continue
                        if is_overlap and self.global_reid is not None:
                            matched_overlap_ptrs.add(id(q_trk))
                            eff_now = 1.0 - float(cost[r, c])
                            g_cur_q = self._reid_gallery.get(old_id) if old_id > 0 else None
                            q_is_mov = q_trk.is_locally_moving(timestamp_s, fh_img) or (
                                g_cur_q is not None and g_cur_q.is_moving_by_cam.get(self.camera_id, False)
                            )
                            if q_is_mov:
                                fast_ok = (
                                    eff_now >= self.global_reid.cross_cam_overlap_fast_sim
                                    and row_margin >= 0.06
                                    and col_margin >= 0.06
                                )
                                req_hits = self.global_reid.cross_cam_overlap_confirm_hits
                            else:
                                # Stationary seated overlap: no single-frame fast merge unless near-identical (>=0.86)
                                fast_ok = eff_now >= 0.86 and row_margin >= 0.08 and col_margin >= 0.08
                                req_hits = max(3, self.global_reid.cross_cam_overlap_confirm_hits)
                            if not fast_ok:
                                if old_id < 0:
                                    q_trk.overlap_vote_gid = gid
                                    q_trk.overlap_vote_count = 1
                                    continue
                                if q_trk.overlap_vote_gid == gid:
                                    q_trk.overlap_vote_count += 1
                                else:
                                    q_trk.overlap_vote_gid = gid
                                    q_trk.overlap_vote_count = 1
                                if q_trk.overlap_vote_count < req_hits:
                                    continue
                        if old_id > 0:
                            if self.global_reid is not None:
                                merged_ok = self.global_reid.merge_entries(
                                    old_id,
                                    gid,
                                    self.reid_max_embeddings_per_id,
                                    self.reid_recent_embeddings_per_id,
                                    initiator_cam=self.camera_id,
                                )
                                if not merged_ok:
                                    continue
                            else:
                                self._reid_gallery.pop(old_id, None)
                            active_confirmed_ids.discard(old_id)
                            present_ids.discard(old_id)
                            self.last_id_remaps[old_id] = gid
                        q_trk.track_id = gid
                        q_trk.confirmed = True
                        q_trk.reid_matched = True
                        q_trk.reid_recheck_until_ts = 0.0
                        q_trk.reid_pending_embs.clear()
                        q_trk.reid_pending_colors.clear()
                        q_trk.overlap_vote_gid = None
                        q_trk.overlap_vote_count = 0
                        active_confirmed_ids.add(gid)
                        present_ids.add(gid)
                        self.reid_matches += 1
                        if is_cross and prev_cam is not None:
                            self.cross_cam_matches += 1
                            q_trk.prev_camera_id = prev_cam
                            q_trk.camera_handoff = (
                                f"{prev_cam}<->{self.camera_id} (overlap)"
                                if is_overlap
                                else f"{prev_cam}->{self.camera_id} ({dt_tr:.1f}s)"
                            )
                            if self.global_reid is not None:
                                ho = self.global_reid.record_handoff(
                                    entry, prev_cam, self.camera_id, timestamp_s, dt_tr, raw_sim, boost, is_overlap=is_overlap
                                )
                                self.last_handoffs.append(ho)
                        else:
                            entry.record_visit(self.camera_id, timestamp_s)
                        entry.last_seen_ts = timestamp_s
                        entry.last_bbox = q_trk.reid_bbox
                        entry.last_camera_id = self.camera_id
                        entry.last_seen_by_cam[self.camera_id] = timestamp_s
                        entry.last_bbox_by_cam[self.camera_id] = q_trk.reid_bbox
                        entry.seen_frames += 1
                        bx1, by1, bx2, by2 = q_trk.reid_bbox
                        b_ar = max(1.0, by2 - by1) / max(1.0, bx2 - bx1)
                        entry.max_aspect_ratio = max(entry.max_aspect_ratio, b_ar)
                        if cross_cap_mask.get(id(q_trk), False):
                            entry.ever_full_body = True
                        if clean_mask.get(id(q_trk), False) and usable_mask.get(id(q_trk), False):
                            add_v = cur_emb if cur_emb is not None else mean_vec
                            entry.update_cam_emb(self.camera_id, add_v)
                            entry.add_embedding(
                                add_v,
                                self.reid_max_embeddings_per_id,
                                self.reid_recent_embeddings_per_id,
                                color_emb=q_col,
                                min_proto_sim=0.60 if is_cross else 0.55,
                            )
                            q_trk.last_reid_enroll_ts = timestamp_s
                            q_trk.last_reid_enroll_bbox = q_trk.reid_bbox
                    for q_trk, _, _, _ in query_vecs:
                        if id(q_trk) not in matched_overlap_ptrs and (
                            id(q_trk) in overlap_query_ptrs or q_trk.overlap_vote_gid is not None
                        ):
                            q_trk.overlap_vote_gid = None
                            q_trk.overlap_vote_count = 0

                for q in newly_confirmed:
                    if q.track_id < 0:
                        q.track_id = self._alloc_id()
                        q.reid_recheck_until_ts = timestamp_s + self.reid_recheck_window_s
                        q.last_reid_recheck_ts = timestamp_s if id(q) in queried_ids else -1e9
                        active_confirmed_ids.add(q.track_id)
                        present_ids.add(q.track_id)
            else:
                for q in newly_confirmed:
                    q.track_id = self._alloc_id()
                    q.reid_recheck_until_ts = timestamp_s + self.reid_recheck_window_s
                    q.last_reid_recheck_ts = -1e9
                    active_confirmed_ids.add(q.track_id)
                    present_ids.add(q.track_id)

            cross_cap_ids: set[int] = set()
            for t in active_humans:
                if not (t.confirmed and t.track_id > 0):
                    continue
                if cross_cap_mask.get(id(t), False):
                    cross_cap_ids.add(t.track_id)
                if t.reid_recheck_until_ts > 0.0 and timestamp_s > t.reid_recheck_until_ts:
                    t.reid_pending_embs.clear()
                    t.reid_pending_colors.clear()
                    t.reid_recheck_until_ts = 0.0
                entry = self._reid_gallery.get(t.track_id)
                bx1, by1, bx2, by2 = t.reid_bbox
                b_ar = max(1.0, by2 - by1) / max(1.0, bx2 - bx1)
                if entry is not None:
                    entry.last_seen_ts = timestamp_s
                    entry.last_bbox = t.reid_bbox
                    entry.last_camera_id = self.camera_id
                    entry.last_seen_by_cam[self.camera_id] = timestamp_s
                    entry.last_bbox_by_cam[self.camera_id] = t.reid_bbox
                    entry.seen_frames += 1
                    entry.max_aspect_ratio = max(entry.max_aspect_ratio, b_ar)
                    if cross_cap_mask.get(id(t), False):
                        entry.ever_full_body = True
                    if t.is_locally_moving(timestamp_s, fh_img):
                        entry.ever_moved = True
                        entry.is_moving_by_cam[self.camera_id] = True
                        entry.last_moving_ts_by_cam[self.camera_id] = timestamp_s
                    entry.record_visit(self.camera_id, timestamp_s)
                if id(t) in due_set:
                    emb = crop_embs.get(id(t))
                    col = crop_colors.get(id(t))
                    if emb is not None:
                        if entry is None:
                            ne = _ReIDGalleryEntry(
                                track_id=t.track_id,
                                embeddings=[emb.copy()],
                                mean_emb=emb.copy(),
                                last_seen_ts=timestamp_s,
                                last_bbox=t.reid_bbox,
                                seen_frames=1,
                                last_camera_id=self.camera_id,
                                ever_moved=t.is_locally_moving(timestamp_s, fh_img),
                                ever_full_body=cross_cap_mask.get(id(t), False),
                                max_aspect_ratio=b_ar,
                            )
                            ne.recent_embs = deque([emb.copy()], maxlen=self.reid_recent_embeddings_per_id)
                            if col is not None:
                                ne.color_embs.append(col.copy())
                            ne.update_cam_emb(self.camera_id, emb)
                            ne.first_seen_by_cam[self.camera_id] = round(float(timestamp_s), 3)
                            ne.last_seen_by_cam[self.camera_id] = timestamp_s
                            ne.last_bbox_by_cam[self.camera_id] = t.reid_bbox
                            if ne.ever_moved:
                                ne.is_moving_by_cam[self.camera_id] = True
                                ne.last_moving_ts_by_cam[self.camera_id] = timestamp_s
                            ne.record_visit(self.camera_id, timestamp_s)
                            self._reid_gallery[t.track_id] = ne
                        else:
                            entry.update_cam_emb(self.camera_id, emb)
                            entry.add_embedding(
                                emb,
                                self.reid_max_embeddings_per_id,
                                self.reid_recent_embeddings_per_id,
                                color_emb=col,
                                min_proto_sim=0.55,
                            )
                        t.last_reid_enroll_ts = timestamp_s
                        t.last_reid_enroll_bbox = t.reid_bbox

            if self.global_reid is not None:
                self.global_reid.set_camera_active_ids(
                    self.camera_id, present_ids, active_confirmed_ids, cross_capable_ids=cross_cap_ids
                )
                vis_boxes_by_gid = {
                    t.track_id: t.reid_bbox
                    for t in active_humans
                    if t.confirmed and t.track_id > 0 and t.time_since_update == 0
                }
                if len(vis_boxes_by_gid) >= 2:
                    self.global_reid.record_coexistence(vis_boxes_by_gid)
                expired = [
                    gid
                    for gid, entry in self._reid_gallery.items()
                    if (not self.global_reid.is_active_anywhere(gid))
                    and (timestamp_s - entry.last_seen_ts) > self.reid_gallery_ttl_s
                ]
                for gid in expired:
                    del self._reid_gallery[gid]
                if expired:
                    self.global_reid.prune_coexistence(set(self._reid_gallery.keys()))
                while len(self._reid_gallery) > self.reid_max_gallery_ids:
                    inactive = [
                        (e.last_seen_ts, gid)
                        for gid, e in self._reid_gallery.items()
                        if not self.global_reid.is_active_anywhere(gid)
                    ]
                    if not inactive:
                        break
                    _, oldest_gid = min(inactive)
                    del self._reid_gallery[oldest_gid]
            else:
                expired = [
                    gid
                    for gid, entry in self._reid_gallery.items()
                    if gid not in active_confirmed_ids and (timestamp_s - entry.last_seen_ts) > self.reid_gallery_ttl_s
                ]
                for gid in expired:
                    del self._reid_gallery[gid]
                while len(self._reid_gallery) > self.reid_max_gallery_ids:
                    inactive = [(e.last_seen_ts, gid) for gid, e in self._reid_gallery.items() if gid not in active_confirmed_ids]
                    if not inactive:
                        break
                    _, oldest_gid = min(inactive)
                    del self._reid_gallery[oldest_gid]

    def stats(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "active_tracks": len(self._tracks),
            "reid_enabled": self.reid_enabled,
            "reid_backend": self.reid_embedder.backend if self.reid_embedder is not None else None,
            "reid_device": self.reid_embedder.device if self.reid_embedder is not None else None,
            "reid_gallery_size": len(self._reid_gallery),
            "reid_matches": self.reid_matches,
            "cross_cam_matches": self.cross_cam_matches,
            "shared_gallery": self.global_reid is not None,
        }

    def update(
        self,
        detections: Sequence[Detection],
        timestamp_s: float,
        frame: Optional[np.ndarray] = None,
    ) -> list[TrackedObject]:
        """Advance Kalman predictions, associate detections, preserve returning human IDs via Re-ID, and emit tracks."""
        self.last_id_remaps.clear()
        self.last_handoffs.clear()
        ts_f = float(timestamp_s)
        if self._last_ts is None:
            dt = 1.0 / 10.0
        else:
            dt = max(0.01, min(2.0, ts_f - self._last_ts))
        self._last_ts = ts_f

        for trk in self._tracks:
            if dt > 1.2:
                trk.kf.x[4:8] = 0.0
            elif trk.category == "human" and trk.time_since_update >= 1:
                trk.kf.x[4:8] *= 0.5
            trk.kf.predict(dt)
            trk.age += 1
            trk.time_since_update += 1
            trk.time_since_update_s += dt

        next_tracks: list[_Track] = []
        for cat in ("human", "vehicle"):
            cat_tracks = [t for t in self._tracks if t.category == cat]
            cat_dets = [d for d in detections if d.category == cat]
            cat_dist_ratio = self.human_max_center_dist_ratio if cat == "human" else self.max_center_dist_ratio
            cat_max_coast = 2 if cat == "human" else 999
            next_tracks.extend(
                self._update_category(
                    cat,
                    cat_tracks,
                    cat_dets,
                    max_center_dist_ratio=cat_dist_ratio,
                    max_coast_for_center=cat_max_coast,
                    timestamp_s=ts_f,
                )
            )

        self._tracks = next_tracks

        if self.reid_enabled and frame is not None:
            self._run_human_reid(frame, ts_f)

        for t in sorted(
            (trk for trk in self._tracks if trk.confirmed and trk.track_id < 0),
            key=lambda trk: abs(trk.track_id),
        ):
            t.track_id = self._alloc_id()

        if self.global_reid is not None and not (self.reid_enabled and frame is not None):
            pres = {t.track_id for t in self._tracks if t.category == "human" and t.confirmed and t.track_id > 0 and t.time_since_update == 0}
            aliv = {t.track_id for t in self._tracks if t.category == "human" and t.confirmed and t.track_id > 0}
            self.global_reid.set_camera_active_ids(self.camera_id, pres, aliv)

        outputs = [
            TrackedObject(
                track_id=t.track_id,
                category=t.category,
                class_id=t.class_id,
                label=t.label,
                bbox=t.kf.bbox,
                conf=t.conf,
                hits=t.hits,
                age=t.age,
                time_since_update=t.time_since_update,
                keypoints_xy=t.keypoints_xy,
                keypoints_conf=t.keypoints_conf,
                prev_camera_id=t.prev_camera_id,
                camera_handoff=t.camera_handoff,
            )
            for t in self._tracks
            if t.confirmed and t.time_since_update == 0
        ]
        outputs.sort(key=lambda o: o.track_id)
        return outputs


# Cell 5 [framework]: Scale-Invariant & Pose-Vector Movement Analyzer (MotionAnalyzer)
_CARDINALS = ("E", "SE", "S", "SW", "W", "NW", "N", "NE")


def compute_direction(vx: float, vy: float) -> tuple[float, str]:
    """Convert image-space velocity (vx, vy) into compass degrees (0=E, 90=S) and cardinal."""
    deg = math.degrees(math.atan2(vy, vx)) % 360.0
    idx = int(((deg + 22.5) % 360.0) // 45.0)
    return round(deg, 1), _CARDINALS[idx]


def compute_region(nx: float, ny: float) -> str:
    """Map normalized position (0..1, 0..1) into a 3x3 frame sector label."""
    col = "left" if nx < (1.0 / 3.0) else ("right" if nx > (2.0 / 3.0) else "center")
    row = "top" if ny < (1.0 / 3.0) else ("bottom" if ny > (2.0 / 3.0) else "mid")
    if row == "mid" and col == "center":
        return "center"
    return f"{row}-{col}"


@dataclass
class _TrackMotionState:
    anchor_ema: tuple[float, float]
    stationary_origin: tuple[float, float]
    last_seen_ts: float
    history: deque = field(default_factory=deque)  # (ts, ax, ay, scale)
    pose_history: deque = field(default_factory=deque)  # (ts, rel_xy_px, valid_mask, ref_scale)
    trajectory_px: deque = field(default_factory=deque)
    state: str = "STATIONARY"
    motion_trigger: Optional[str] = None
    on_streak: int = 0
    off_streak: int = 0
    still_since_ts: Optional[float] = None
    last_core_xy: Optional[np.ndarray] = None
    last_pose_ts: float = -1e9
    last_pose_result: tuple[float, float] = (0.0, 0.0)


class MotionAnalyzer:
    """Classifies tracked humans/vehicles as MOVING vs STATIONARY with localization & pose support."""

    def __init__(self, motion_cfg: dict[str, Any], max_age_s: float = 2.0) -> None:
        self.window_s = float(motion_cfg.get("window_s", 1.5))
        self.ema_alpha = float(motion_cfg.get("ema_alpha", 0.65))
        self.move_disp_norm_thresh = float(motion_cfg.get("move_disp_norm_thresh", 0.40))
        self.anchor_disp_norm_thresh = float(motion_cfg.get("anchor_disp_norm_thresh", 0.60))
        self.move_speed_norm_thresh = float(motion_cfg.get("move_speed_norm_thresh", 0.25))
        self.stop_disp_norm_thresh = float(motion_cfg.get("stop_disp_norm_thresh", 0.08))
        self.stop_speed_norm_thresh = float(motion_cfg.get("stop_speed_norm_thresh", 0.06))
        self.min_disp_px_1080p = float(motion_cfg.get("min_disp_px_1080p", 40.0))
        self.streak_on = int(motion_cfg.get("streak_on", 5))
        self.streak_off = int(motion_cfg.get("streak_off", 5))
        self.trajectory_max_points = int(motion_cfg.get("trajectory_max_points", 30))
        self.prune_after_s = float(max_age_s) + float(motion_cfg.get("track_prune_grace_s", 4.0))

        self.pose_kpt_conf = float(motion_cfg.get("pose_keypoint_conf", 0.5))
        self.pose_disp_norm_thresh = float(motion_cfg.get("pose_keypoint_disp_norm_thresh", 0.32))
        self._core_kpt_idx = np.array([0, 5, 6, 11, 12], dtype=np.int64)
        self._states: dict[int, _TrackMotionState] = {}

    def _compute_pose_motion(
        self,
        st: _TrackMotionState,
        timestamp_s: float,
        kpts_xy: Optional[np.ndarray],
        kpts_conf: Optional[np.ndarray],
        ref_scale: float,
    ) -> tuple[float, float]:
        """Measure global core-body (nose/shoulders/hips) displacement to catch stand-ups while ignoring arm micro-motion."""
        if kpts_xy is None or kpts_conf is None or kpts_xy.shape != (17, 2):
            return st.last_pose_result if (timestamp_s - st.last_pose_ts) <= 0.5 else (0.0, 0.0)
        core_xy = kpts_xy[self._core_kpt_idx]
        if st.last_core_xy is not None and np.array_equal(core_xy, st.last_core_xy):
            return st.last_pose_result if (timestamp_s - st.last_pose_ts) <= 0.5 else (0.0, 0.0)
        core_conf = kpts_conf[self._core_kpt_idx]
        valid = (core_conf >= self.pose_kpt_conf) & (core_xy[:, 0] > 0) & (core_xy[:, 1] > 0)
        if int(valid.sum()) < 3:
            st.last_core_xy = core_xy.copy()
            st.last_pose_ts = timestamp_s
            st.last_pose_result = (0.0, 0.0)
            return 0.0, 0.0

        st.pose_history.append((timestamp_s, core_xy.copy(), valid, ref_scale))
        while len(st.pose_history) > 2 and (timestamp_s - st.pose_history[1][0]) >= self.window_s:
            st.pose_history.popleft()

        if len(st.pose_history) < 2:
            res = (0.0, 0.0)
        else:
            _, old_xy, old_valid, old_scale = st.pose_history[0]
            both = valid & old_valid
            if int(both.sum()) < 3:
                res = (0.0, 0.0)
            else:
                diffs_px = np.linalg.norm(core_xy[both] - old_xy[both], axis=1)
                core_px = float(np.median(diffs_px))
                avg_scale = max(20.0, 0.5 * (ref_scale + old_scale))
                res = (core_px, core_px / avg_scale)
        st.last_core_xy = core_xy.copy()
        st.last_pose_ts = timestamp_s
        st.last_pose_result = res
        return res

    def update(
        self,
        tracks: Sequence[TrackedObject],
        frame_shape: tuple[int, int],
        timestamp_s: float,
        id_remaps: Optional[dict[int, int]] = None,
    ) -> list[TrackMotionResult]:
        """Evaluate motion state, speed, direction, region, and trajectory for confirmed tracks."""
        if id_remaps:
            for old_id, new_id in id_remaps.items():
                st_old = self._states.pop(old_id, None)
                if st_old is not None:
                    self._states[new_id] = st_old
        frame_h, frame_w = int(frame_shape[0]), int(frame_shape[1])
        min_px = max(8.0, self.min_disp_px_1080p * (frame_h / 1080.0))
        results: list[TrackMotionResult] = []

        for trk in tracks:
            x1, y1, x2, y2 = trk.bbox
            bw = max(2.0, x2 - x1)
            bh = max(2.0, y2 - y1)
            raw_ax = 0.5 * (x1 + x2)
            # Humans: box centre (desks/chairs occlude feet -> bottom edge jitters). Vehicles: bottom-centre.
            raw_ay = 0.5 * (y1 + y2) if trk.category == "human" else y2
            ref_scale = max(20.0, math.hypot(bw, bh))

            st = self._states.get(trk.track_id)
            if st is None:
                st = _TrackMotionState(
                    anchor_ema=(raw_ax, raw_ay),
                    stationary_origin=(raw_ax, raw_ay),
                    last_seen_ts=timestamp_s,
                    trajectory_px=deque([(round(raw_ax, 1), round(raw_ay, 1))], maxlen=self.trajectory_max_points),
                )
                st.history.append((timestamp_s, raw_ax, raw_ay, ref_scale))
                self._states[trk.track_id] = st
                ax, ay = raw_ax, raw_ay
            else:
                dt_step = timestamp_s - st.last_seen_ts
                raw_jump_px = math.hypot(raw_ax - st.anchor_ema[0], raw_ay - st.anchor_ema[1])
                if dt_step > 1.5 or (dt_step < 0.8 and raw_jump_px > 1.25 * ref_scale):
                    st.anchor_ema = (raw_ax, raw_ay)
                    st.stationary_origin = (raw_ax, raw_ay)
                    st.history.clear()
                    st.history.append((timestamp_s, raw_ax, raw_ay, ref_scale))
                    st.pose_history.clear()
                    st.trajectory_px.clear()
                    st.trajectory_px.append((round(raw_ax, 1), round(raw_ay, 1)))
                    st.on_streak = 0
                    st.off_streak = 0
                    st.state = "STATIONARY"
                    st.motion_trigger = None
                    st.still_since_ts = None
                    st.last_core_xy = None
                    st.last_pose_ts = -1e9
                    st.last_pose_result = (0.0, 0.0)
                    st.last_seen_ts = timestamp_s
                    ax, ay = raw_ax, raw_ay
                else:
                    prev_ax, prev_ay = st.anchor_ema
                    ax = self.ema_alpha * raw_ax + (1.0 - self.ema_alpha) * prev_ax
                    ay = self.ema_alpha * raw_ay + (1.0 - self.ema_alpha) * prev_ay
                    st.anchor_ema = (ax, ay)
                    st.last_seen_ts = timestamp_s
                    st.history.append((timestamp_s, ax, ay, ref_scale))
                    while len(st.history) > 2 and (timestamp_s - st.history[1][0]) >= self.window_s:
                        st.history.popleft()
                    if not st.trajectory_px or math.hypot(ax - st.trajectory_px[-1][0], ay - st.trajectory_px[-1][1]) >= 2.0:
                        st.trajectory_px.append((round(ax, 1), round(ay, 1)))

            t0, x0, y0, s0 = st.history[0]
            dt_win = max(1e-3, timestamp_s - t0)
            dx = ax - x0
            dy = ay - y0
            net_disp_px = math.hypot(dx, dy)
            avg_scale = max(20.0, 0.5 * (ref_scale + s0))
            net_disp_norm = net_disp_px / avg_scale

            ox, oy = st.stationary_origin
            anchor_disp_px = math.hypot(ax - ox, ay - oy)
            anchor_disp_norm = anchor_disp_px / avg_scale

            vx = dx / dt_win
            vy = dy / dt_win
            speed_px_s = math.hypot(vx, vy)
            speed_norm_s = speed_px_s / avg_scale

            pose_disp_px, pose_disp_norm = (
                self._compute_pose_motion(st, timestamp_s, trk.keypoints_xy, trk.keypoints_conf, ref_scale)
                if trk.category == "human"
                else (0.0, 0.0)
            )

            # Big-movement only: real displacement AND sustained speed required so stale anchor_disp_norm never traps still people.
            disp_motion = (
                len(st.history) >= 2
                and max(net_disp_px, anchor_disp_px) >= min_px
                and (
                    (net_disp_norm >= self.move_disp_norm_thresh and speed_norm_s >= self.move_speed_norm_thresh)
                    or (
                        anchor_disp_norm >= self.anchor_disp_norm_thresh
                        and speed_norm_s >= max(self.stop_speed_norm_thresh * 1.5, self.move_speed_norm_thresh * 0.6)
                    )
                )
            )
            pose_motion = (
                pose_disp_px >= min_px and pose_disp_norm >= self.pose_disp_norm_thresh
            )
            is_motion_signal = disp_motion or pose_motion
            is_still_signal = (
                not pose_motion
                and net_disp_norm < self.stop_disp_norm_thresh
                and speed_norm_s < self.stop_speed_norm_thresh
            )

            just_started = False
            just_stopped = False
            if st.state == "STATIONARY":
                if is_still_signal:
                    st.still_since_ts = timestamp_s if st.still_since_ts is None else st.still_since_ts
                    if (timestamp_s - st.still_since_ts) >= 2.0:
                        st.stationary_origin = (ax, ay)
                else:
                    st.still_since_ts = None
                if is_motion_signal:
                    st.on_streak += 1
                    if st.on_streak >= self.streak_on:
                        st.state = "MOVING"
                        st.motion_trigger = "displacement" if disp_motion else "pose_core"
                        st.on_streak = 0
                        st.off_streak = 0
                        st.still_since_ts = None
                        just_started = True
                else:
                    st.on_streak = 0
            else:
                if disp_motion:
                    st.motion_trigger = "displacement"
                elif pose_motion and st.motion_trigger is None:
                    st.motion_trigger = "pose_core"

                if is_still_signal:
                    st.off_streak += 1
                    if st.off_streak >= self.streak_off:
                        st.state = "STATIONARY"
                        st.motion_trigger = None
                        st.stationary_origin = (ax, ay)
                        st.off_streak = 0
                        st.on_streak = 0
                        st.still_since_ts = None
                        just_stopped = True
                else:
                    st.off_streak = 0

            nx = float(np.clip(ax / max(1, frame_w), 0.0, 1.0))
            ny = float(np.clip(ay / max(1, frame_h), 0.0, 1.0))
            if st.state == "MOVING" and net_disp_px >= min_px:
                dir_deg, dir_card = compute_direction(vx, vy)
            else:
                dir_deg, dir_card = None, None

            results.append(
                TrackMotionResult(
                    track_id=trk.track_id,
                    category=trk.category,
                    label=trk.label,
                    conf=round(trk.conf, 3),
                    state=st.state,
                    motion_trigger=st.motion_trigger if st.state == "MOVING" else None,
                    just_started_moving=just_started,
                    just_stopped_moving=just_stopped,
                    bbox_px=(round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)),
                    bbox_norm=(
                        round(float(np.clip(x1 / frame_w, 0.0, 1.0)), 4),
                        round(float(np.clip(y1 / frame_h, 0.0, 1.0)), 4),
                        round(float(np.clip(x2 / frame_w, 0.0, 1.0)), 4),
                        round(float(np.clip(y2 / frame_h, 0.0, 1.0)), 4),
                    ),
                    position_px=(round(ax, 1), round(ay, 1)),
                    position_norm=(round(nx, 4), round(ny, 4)),
                    region=compute_region(nx, ny),
                    velocity_px_s=(round(vx, 1), round(vy, 1)),
                    speed_px_s=round(speed_px_s, 1),
                    speed_norm_s=round(speed_norm_s, 3),
                    pose_disp_norm=round(pose_disp_norm, 3),
                    direction_deg=dir_deg,
                    direction_cardinal=dir_card,
                    trajectory_px=list(st.trajectory_px),
                    net_disp_px=round(net_disp_px, 1),
                    net_disp_norm=round(net_disp_norm, 3),
                    keypoints_xy=trk.keypoints_xy,
                    keypoints_conf=trk.keypoints_conf,
                    prev_camera_id=trk.prev_camera_id,
                    camera_handoff=trk.camera_handoff,
                )
            )

        stale_ids = [
            tid for tid, st in self._states.items() if (timestamp_s - st.last_seen_ts) > self.prune_after_s
        ]
        for tid in stale_ids:
            del self._states[tid]

        return results


# Cell 6 [framework]: HUD Renderer, JPEG Ring Buffer, AsyncClipWriter & JSONL/CSV Loggers
def draw_annotations(
    frame: np.ndarray,
    camera_id: str,
    timestamp_s: float,
    results: Sequence[TrackMotionResult],
    fps: float = 0.0,
    draw_stationary: bool = True,
    pose_kpt_conf: float = 0.30,
    draw_hud: bool = False,
) -> np.ndarray:
    """Draw clean, unobtrusive bounding boxes, pose skeletons, motion trails, and compact ID labels (no blocking HUD overlay)."""
    vis = frame.copy()
    h, w = vis.shape[:2]
    ui_scale = max(0.85, h / 720.0)
    box_thick = max(3, int(round(3.0 * ui_scale)))
    static_thick = max(2, int(round(2.0 * ui_scale)))
    font_moving = round(0.86 * ui_scale, 2)
    font_static = round(0.70 * ui_scale, 2)
    moving_humans = 0
    moving_vehicles = 0
    stationary_count = 0

    def _draw_clean_label(img: np.ndarray, text: str, x: int, y_top: int, fscale: float, fg: tuple[int, int, int], thick: int = 2) -> None:
        (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, fscale, thick)
        tx = max(3, min(img.shape[1] - tw - 4, x + 2))
        ty = max(th + 6, y_top - 6)
        # Bold high-contrast dark outline (crystal clear on 2x2 mosaic, zero opaque block hiding background!)
        cv2.putText(img, text, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, fscale, (0, 0, 0), thick + 3, cv2.LINE_AA)
        cv2.putText(img, text, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, fscale, fg, thick, cv2.LINE_AA)

    for r in results:
        x1, y1, x2, y2 = [int(round(v)) for v in r.bbox_px]
        if r.state == "STATIONARY":
            stationary_count += 1
            if not draw_stationary:
                continue
            cv2.rectangle(vis, (x1, y1), (x2, y2), (210, 220, 230), static_thick)
            from_txt = f" ({r.prev_camera_id})" if r.prev_camera_id else ""
            _draw_clean_label(vis, f"ID{r.track_id}{from_txt}", x1, y1, font_static, (255, 255, 255), thick=2)
            continue

        if r.category == "human":
            moving_humans += 1
            color = (50, 250, 100)
        else:
            moving_vehicles += 1
            color = (30, 170, 255)

        cv2.rectangle(vis, (x1, y1), (x2, y2), color, box_thick)

        # Draw 17-keypoint skeleton for moving humans when available
        if r.category == "human" and r.keypoints_xy is not None and r.keypoints_conf is not None:
            pts = r.keypoints_xy
            confs = r.keypoints_conf
            for a, b in POSE_SKELETON:
                if confs[a] >= pose_kpt_conf and confs[b] >= pose_kpt_conf and pts[a][0] > 0 and pts[b][0] > 0:
                    cv2.line(
                        vis,
                        (int(round(pts[a][0])), int(round(pts[a][1]))),
                        (int(round(pts[b][0])), int(round(pts[b][1]))),
                        (255, 220, 40),
                        2,
                        cv2.LINE_AA,
                    )
            for k in range(len(pts)):
                if confs[k] >= pose_kpt_conf and pts[k][0] > 0 and pts[k][1] > 0:
                    cv2.circle(vis, (int(round(pts[k][0])), int(round(pts[k][1]))), 4, (0, 255, 255), -1)

        # Motion trail
        if len(r.trajectory_px) >= 2:
            trail_pts = np.array(
                [[int(round(px)), int(round(py))] for px, py in r.trajectory_px],
                dtype=np.int32,
            )
            cv2.polylines(vis, [trail_pts], isClosed=False, color=color, thickness=box_thick, lineType=cv2.LINE_AA)

        # Direction arrow from foot anchor along velocity vector
        ax, ay = int(round(r.position_px[0])), int(round(r.position_px[1]))
        vx, vy = r.velocity_px_s
        speed = math.hypot(vx, vy)
        if speed > 1.0:
            arrow_len = min(65.0, max(20.0, speed * 0.40))
            tx = int(round(ax + (vx / speed) * arrow_len))
            ty = int(round(ay + (vy / speed) * arrow_len))
            cv2.arrowedLine(vis, (ax, ay), (tx, ty), (0, 255, 255), box_thick, tipLength=0.35)

        dir_txt = r.direction_cardinal or ("STANDUP" if r.motion_trigger == "pose_core" else "MOVE")
        from_txt = f" [{r.prev_camera_id}]" if r.prev_camera_id else ""
        tag = f"ID{r.track_id}{from_txt} {dir_txt}"
        _draw_clean_label(vis, tag, x1, y1, font_moving, color, thick=2)

    if draw_hud:
        hud_h = max(34, int(round(34 * ui_scale)))
        strip = vis[:hud_h].copy()
        cv2.rectangle(strip, (0, 0), (w, hud_h), (18, 20, 24), -1)
        cv2.addWeighted(strip, 0.60, vis[:hud_h], 0.40, 0, vis[:hud_h])
        hud = f"{camera_id} | {fps:.1f} FPS | MOV={moving_humans + moving_vehicles} | STAT={stationary_count}"
        cv2.putText(vis, hud, (10, int(round(hud_h * 0.68))), cv2.FONT_HERSHEY_SIMPLEX, round(0.55 * ui_scale, 2), (245, 245, 245), 1, cv2.LINE_AA)
    return vis


class AsyncClipWriter:
    """Background thread encoding JPEG-buffered or raw alert clips without blocking GPU inference."""

    def __init__(self, max_queue_size: int = 128) -> None:
        self._q: queue.Queue = queue.Queue(maxsize=max_queue_size)
        self._thread = threading.Thread(target=self._worker, name="AsyncClipWriter", daemon=True)
        self._closed = False
        self.written_clips: list[str] = []
        self.dropped_clips = 0
        self._thread.start()

    def submit(
        self,
        clip_path: Path,
        encoded_frames: list[bytes | np.ndarray],
        fps: float,
        size: tuple[int, int],
        on_done: Optional[Callable[[Path], None]] = None,
    ) -> bool:
        if self._closed or not encoded_frames:
            return False
        try:
            self._q.put_nowait((clip_path, encoded_frames, fps, size, on_done))
            return True
        except queue.Full:
            self.dropped_clips += 1
            return False

    def _worker(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                self._q.task_done()
                break
            clip_path, encoded_frames, fps, size, on_done = item
            try:
                writer, actual_path = open_video_writer(clip_path, fps, size)
                for buf in encoded_frames:
                    if isinstance(buf, (bytes, bytearray)):
                        arr = np.frombuffer(buf, dtype=np.uint8)
                        bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                    else:
                        bgr = buf
                    if bgr is not None:
                        if (bgr.shape[1], bgr.shape[0]) != size:
                            bgr = cv2.resize(bgr, size)
                        writer.write(bgr)
                writer.release()
                self.written_clips.append(str(actual_path))
                if on_done is not None:
                    on_done(actual_path)
            finally:
                self._q.task_done()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._q.join()
            self._q.put(None)
            self._thread.join(timeout=10.0)


@dataclass
class _ActiveIncident:
    event_id: str
    start_ts: float
    clip_start_ts: float
    last_motion_ts: float
    last_log_ts: float
    frames: list[bytes | np.ndarray]
    peak_frame: np.ndarray
    peak_score: tuple[int, float]
    before_frame: Optional[np.ndarray] = None
    after_frame: Optional[np.ndarray] = None
    after_results: list[TrackMotionResult] = field(default_factory=list)
    start_regions: set[str] = field(default_factory=set)
    tracks: dict[int, dict[str, Any]] = field(default_factory=dict)
    first_frame_ts: float = 0.0
    last_frame_ts: float = 0.0
    is_live_clip: bool = False


class CameraOutputManager:
    """Per-camera JPEG pre-event ring buffer, alert clips, before/peak/after snapshots, and JSONL/CSV logs."""

    CSV_FIELDS = [
        "event_id",
        "camera_id",
        "track_id",
        "category",
        "label",
        "motion_trigger",
        "prev_camera_id",
        "camera_handoff",
        "start_ts",
        "end_ts",
        "duration_s",
        "start_pos_norm",
        "end_pos_norm",
        "regions_visited",
        "primary_direction",
        "max_speed_px_s",
        "after_scene_status",
        "origin_place_status",
        "clip_path",
        "before_snapshot_path",
        "snapshot_path",
        "after_snapshot_path",
        "before_after_snapshot_path",
    ]

    def __init__(
        self,
        camera_id: str,
        output_cfg: dict[str, Any],
        clip_writer: AsyncClipWriter,
        jsonl_path: Optional[Path] = None,
        csv_path: Optional[Path] = None,
        io_lock: Optional[threading.Lock] = None,
        file_prefix: str = "",
        save_annotated_override: Optional[bool] = None,
    ) -> None:
        self.camera_id = camera_id
        self.cfg = output_cfg
        self.clip_writer = clip_writer
        self._io_lock = io_lock or threading.Lock()
        self.file_prefix = file_prefix

        out_root = Path(str(output_cfg.get("output_dir", "outputs")))
        if not out_root.is_absolute():
            out_root = PROJECT_ROOT / out_root
        self.out_root = out_root

        self.annotated_dir = out_root / "annotated_videos"
        self.clips_dir = out_root / "alert_clips"
        self.snapshots_dir = out_root / "snapshots"
        self.logs_dir = out_root / "logs"
        for d in (self.annotated_dir, self.clips_dir, self.snapshots_dir, self.logs_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.jsonl_path = jsonl_path or (self.logs_dir / f"{file_prefix}events.jsonl")
        self.csv_path = csv_path or (self.logs_dir / f"{file_prefix}events.csv")
        # If an older CSV has a different header (schema changed), rotate it so columns never get mixed.
        try:
            if self.csv_path.is_file() and self.csv_path.stat().st_size > 0:
                with self.csv_path.open("r", encoding="utf-8", newline="") as fh:
                    old_header = next(csv.reader(fh), [])
                if old_header != self.CSV_FIELDS:
                    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    self.csv_path.rename(self.csv_path.with_name(f"{self.csv_path.stem}_old_{stamp}.csv"))
        except OSError:
            pass

        self.save_annotated_video = (
            bool(save_annotated_override)
            if save_annotated_override is not None
            else bool(output_cfg.get("save_annotated_video", True))
        )
        self.draw_stationary = bool(output_cfg.get("draw_stationary", True))
        self.save_alert_clips = bool(output_cfg.get("save_alert_clips", True))
        self.save_snapshots = bool(output_cfg.get("save_snapshots", True))
        self.pre_event_s = float(output_cfg.get("pre_event_s", 3.0))
        self.post_event_s = float(output_cfg.get("post_event_s", 3.0))
        self.max_clip_s = float(output_cfg.get("max_clip_s", 30.0))
        self.clip_fps = float(output_cfg.get("clip_fps", 10.0))
        self.compress_buffer = bool(output_cfg.get("clip_compress_buffer", True))
        self.clip_max_width = int(output_cfg.get("clip_max_width", 1280))
        self.jpeg_quality = int(output_cfg.get("clip_jpeg_quality", 80))
        self.log_update_interval_s = float(output_cfg.get("log_update_interval_s", 1.0))

        pre_len = max(1, int(math.ceil(self.pre_event_s * self.clip_fps)))
        self._buf_lock = threading.Lock()
        self._pre_buffer: deque[bytes | np.ndarray] = deque(maxlen=pre_len)
        self._pre_buffer_ts: deque[float] = deque(maxlen=pre_len)
        self._latest_results: list[TrackMotionResult] = []
        self._latest_fps: float = self.clip_fps
        self._clip_size: Optional[tuple[int, int]] = None
        self._last_buffered_key: Optional[tuple[int, bool]] = None

        self._annotated_writer: Optional[cv2.VideoWriter] = None
        self.annotated_video_path: Optional[Path] = None

        self._event_seq = 0
        self._incident: Optional[_ActiveIncident] = None
        self.frames_processed = 0
        self.total_incidents = 0
        self.moving_tracks_logged = 0
        self.alert_clips: list[str] = []
        self.snapshots: list[str] = []

    def _resize_for_clip(self, frame: np.ndarray) -> np.ndarray:
        h, w = frame.shape[:2]
        if w > self.clip_max_width:
            scale = self.clip_max_width / float(w)
            new_w = self.clip_max_width
            new_h = max(2, int(round(h * scale)) // 2 * 2)
            resized = cv2.resize(frame, (new_w, new_h))
        else:
            resized = frame
        if self._clip_size is None:
            self._clip_size = (int(resized.shape[1]), int(resized.shape[0]))
        return resized

    def _encode_buffer_frame(self, frame: np.ndarray) -> bytes | np.ndarray:
        resized = self._resize_for_clip(frame)
        if not self.compress_buffer:
            return resized.copy()
        ok, enc = cv2.imencode(".jpg", resized, [cv2.IMWRITE_JPEG_QUALITY, self.jpeg_quality])
        if not ok:
            raise RuntimeError("cv2.imencode('.jpg') failed")
        return enc.tobytes()

    @staticmethod
    def _decode_buffer_frame(item: bytes | np.ndarray) -> Optional[np.ndarray]:
        if isinstance(item, (bytes, bytearray)):
            arr = np.frombuffer(item, dtype=np.uint8)
            return cv2.imdecode(arr, cv2.IMREAD_COLOR)
        return item.copy()

    def push_raw_frame(self, pkt: FramePacket) -> int:
        """Compress and append a frame into the pre-event ring buffer (and active live clip at full clip_fps)."""
        key = (pkt.frame_idx, pkt.is_live)
        with self._buf_lock:
            if self._last_buffered_key == key:
                return 0
            self._last_buffered_key = key
            inc_ref = self._incident if pkt.is_live else None
            res_snap = list(self._latest_results) if inc_ref is not None else []
            fps_snap = self._latest_fps
        item = self._encode_buffer_frame(pkt.frame)
        ann_item = None
        if inc_ref is not None and self.save_alert_clips:
            ann_img = draw_annotations(
                pkt.frame,
                self.camera_id,
                pkt.timestamp_s,
                res_snap,
                fps=fps_snap,
                draw_stationary=self.draw_stationary,
            )
            ann_item = self._encode_buffer_frame(ann_img)
        with self._buf_lock:
            self._pre_buffer.append(item)
            self._pre_buffer_ts.append(float(pkt.timestamp_s))
            if ann_item is not None and self._incident is inc_ref:
                inc_ref.frames.append(ann_item)
                inc_ref.last_frame_ts = max(inc_ref.last_frame_ts, float(pkt.timestamp_s))
        return len(item) if isinstance(item, (bytes, bytearray)) else item.nbytes

    def _write_jsonl(self, payload: dict[str, Any]) -> None:
        line = json.dumps(payload, separators=(",", ":")) + "\n"
        with self._io_lock:
            self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
            with self.jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def _write_csv_rows(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        with self._io_lock:
            self.csv_path.parent.mkdir(parents=True, exist_ok=True)
            needs_header = (not self.csv_path.is_file()) or (self.csv_path.stat().st_size == 0)
            with self.csv_path.open("a", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=self.CSV_FIELDS)
                if needs_header:
                    writer.writeheader()
                writer.writerows(rows)

    def _serialize_moving(self, results: Sequence[TrackMotionResult]) -> list[dict[str, Any]]:
        return [
            {
                "track_id": r.track_id,
                "category": r.category,
                "label": r.label,
                "motion_trigger": r.motion_trigger,
                "prev_camera_id": r.prev_camera_id,
                "camera_handoff": r.camera_handoff,
                "bbox_px": list(r.bbox_px),
                "bbox_norm": list(r.bbox_norm),
                "position_px": list(r.position_px),
                "position_norm": list(r.position_norm),
                "region": r.region,
                "speed_px_s": r.speed_px_s,
                "direction_deg": r.direction_deg,
                "direction_cardinal": r.direction_cardinal,
                "trajectory_px": [list(pt) for pt in r.trajectory_px],
            }
            for r in results
            if r.state == "MOVING"
        ]

    def _update_incident_tracks(self, inc: _ActiveIncident, moving: Sequence[TrackMotionResult], ts: float) -> None:
        for r in moving:
            rec = inc.tracks.get(r.track_id)
            if rec is None:
                rec = {
                    "track_id": r.track_id,
                    "category": r.category,
                    "label": r.label,
                    "triggers": Counter([r.motion_trigger or "displacement"]),
                    "prev_camera_id": r.prev_camera_id or "",
                    "camera_handoff": r.camera_handoff or "",
                    "start_ts": ts,
                    "end_ts": ts,
                    "start_pos_norm": list(r.position_norm),
                    "end_pos_norm": list(r.position_norm),
                    "regions": [r.region],
                    "directions": Counter([r.direction_cardinal] if r.direction_cardinal else []),
                    "max_speed_px_s": r.speed_px_s,
                }
                inc.tracks[r.track_id] = rec
            else:
                rec["end_ts"] = ts
                rec["end_pos_norm"] = list(r.position_norm)
                rec["max_speed_px_s"] = max(rec["max_speed_px_s"], r.speed_px_s)
                if r.prev_camera_id and not rec.get("prev_camera_id"):
                    rec["prev_camera_id"] = r.prev_camera_id
                if r.camera_handoff and not rec.get("camera_handoff"):
                    rec["camera_handoff"] = r.camera_handoff
                rec["triggers"][r.motion_trigger or "displacement"] += 1
                if r.region not in rec["regions"]:
                    rec["regions"].append(r.region)
                if r.direction_cardinal:
                    rec["directions"][r.direction_cardinal] += 1

    def _finalize_incident(self, end_ts: float, split_continuation: bool = False) -> None:
        with self._buf_lock:
            inc = self._incident
            if inc is None:
                return
            self._incident = None
            frames_out = list(inc.frames)

        clip_path_str = ""
        if self.save_alert_clips and frames_out and self._clip_size is not None:
            raw_clip_path = self.clips_dir / f"{self.file_prefix}{inc.event_id}.mp4"
            if inc.is_live_clip and len(frames_out) >= 2 and inc.last_frame_ts > inc.first_frame_ts:
                span_s = max(0.25, float(inc.last_frame_ts) - float(inc.first_frame_ts))
                clip_fps = float(np.clip(len(frames_out) / span_s, 2.0, self.clip_fps))
            else:
                clip_fps = min(self.clip_fps, max(1.0, self.clip_fps))
            submitted_path_holder: list[str] = []

            def _record_path(actual: Path) -> None:
                submitted_path_holder.append(str(actual))

            self.clip_writer.submit(raw_clip_path, frames_out, clip_fps, self._clip_size, on_done=_record_path)
            # Predict actual resolved clip path (mp4v succeeds first on this environment)
            clip_path_str = str(raw_clip_path)
            self.alert_clips.append(clip_path_str)

        before_snap_str = ""
        snap_path_str = ""
        after_snap_str = ""
        before_after_snap_str = ""

        after_objects = [
            {
                "track_id": r.track_id,
                "category": r.category,
                "label": r.label,
                "state": r.state,
                "bbox_px": list(r.bbox_px),
                "position_px": list(r.position_px),
                "position_norm": list(r.position_norm),
                "region": r.region,
            }
            for r in inc.after_results
        ]
        after_scene_status = "EMPTY" if len(after_objects) == 0 else "STILL_IN_FRAME"
        # Per moved track: is its ORIGIN spot now empty? (no after-object box covers its start position)
        ref_h, ref_w = (inc.after_frame.shape[:2] if inc.after_frame is not None else (1, 1))
        origin_status_by_track: dict[int, str] = {}
        for tid, rec in inc.tracks.items():
            sx = rec["start_pos_norm"][0] * ref_w
            sy = rec["start_pos_norm"][1] * ref_h
            covered = False
            for obj in after_objects:
                bx1, by1, bx2, by2 = obj["bbox_px"]
                pad_x = 0.15 * (bx2 - bx1)
                pad_y = 0.15 * (by2 - by1)
                if (bx1 - pad_x) <= sx <= (bx2 + pad_x) and (by1 - pad_y) <= sy <= (by2 + pad_y):
                    covered = True
                    break
            origin_status_by_track[tid] = "OCCUPIED" if covered else "EMPTY"
        origin_occupied = bool(origin_status_by_track) and all(v == "OCCUPIED" for v in origin_status_by_track.values())
        origin_place_status = "OCCUPIED" if origin_occupied else "EMPTY"

        if self.save_snapshots:
            b_vis = None
            a_vis = None
            if inc.before_frame is not None:
                b_vis = inc.before_frame.copy()
                cv2.rectangle(b_vis, (0, 0), (b_vis.shape[1], 38), (20, 20, 20), -1)
                cv2.putText(
                    b_vis,
                    f"BEFORE MOVEMENT | {inc.event_id} | t={inc.start_ts:.1f}s",
                    (12, 26),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.68,
                    (235, 235, 235),
                    2,
                    cv2.LINE_AA,
                )
                b_path = self.snapshots_dir / f"{self.file_prefix}{inc.event_id}_before.jpg"
                cv2.imwrite(str(b_path), b_vis)
                before_snap_str = str(b_path)
                self.snapshots.append(before_snap_str)

            if inc.peak_frame is not None:
                snap_path = self.snapshots_dir / f"{self.file_prefix}{inc.event_id}.jpg"
                cv2.imwrite(str(snap_path), inc.peak_frame)
                snap_path_str = str(snap_path)
                self.snapshots.append(snap_path_str)

            if inc.after_frame is not None:
                a_vis = inc.after_frame.copy()
                h_a, w_a = a_vis.shape[:2]
                cv2.rectangle(a_vis, (0, h_a - 42), (w_a, h_a), (20, 20, 20), -1)
                if after_scene_status == "EMPTY":
                    after_msg = "AFTER MOVEMENT | EMPTY NOW (0 objects in frame)"
                    msg_col = (80, 240, 120)
                elif origin_place_status == "EMPTY":
                    locs = ", ".join(
                        f"ID{o['track_id']} {o['label']}@{o['region']}" for o in after_objects[:3]
                    )
                    after_msg = f"AFTER: EMPTY NOW (origin) | IN FRAME: {locs}"
                    msg_col = (80, 240, 120)
                else:
                    locs = ", ".join(
                        f"ID{o['track_id']} {o['label']}@{o['region']}" for o in after_objects[:3]
                    )
                    after_msg = f"AFTER: STILL IN FRAME ({len(after_objects)}) [{locs}]"
                    msg_col = (0, 220, 255)
                cv2.putText(
                    a_vis,
                    after_msg[:90],
                    (12, h_a - 14),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.62,
                    msg_col,
                    2,
                    cv2.LINE_AA,
                )
                a_path = self.snapshots_dir / f"{self.file_prefix}{inc.event_id}_after.jpg"
                cv2.imwrite(str(a_path), a_vis)
                after_snap_str = str(a_path)
                self.snapshots.append(after_snap_str)

            if inc.before_frame is not None and inc.after_frame is not None:
                # Resize FIRST, then draw text -> labels stay readable regardless of camera resolution (2K/4K).
                target_h = 540

                def _panel(img: np.ndarray) -> np.ndarray:
                    pw = max(2, int(round(img.shape[1] * (target_h / img.shape[0]))))
                    return cv2.resize(img, (pw, target_h), interpolation=cv2.INTER_AREA)

                b_panel = _panel(inc.before_frame)
                a_panel = _panel(inc.after_frame)
                font = cv2.FONT_HERSHEY_SIMPLEX
                top_tracks = sorted(
                    inc.tracks.items(),
                    key=lambda kv: math.hypot(
                        kv[1]["end_pos_norm"][0] - kv[1]["start_pos_norm"][0],
                        kv[1]["end_pos_norm"][1] - kv[1]["start_pos_norm"][1],
                    ),
                    reverse=True,
                )[:5]
                after_by_id = {o["track_id"]: o for o in after_objects}
                for pnl in (b_panel, a_panel):
                    ph, pw = pnl.shape[:2]
                    for tid, rec in top_tracks:
                        cx = int(rec["start_pos_norm"][0] * pw)
                        cy = int(rec["start_pos_norm"][1] * ph)
                        is_before = pnl is b_panel
                        status = origin_status_by_track.get(tid, "EMPTY")
                        col = (0, 200, 255) if is_before else ((80, 240, 120) if status == "EMPTY" else (0, 165, 255))
                        cv2.circle(pnl, (cx, cy), 26, col, 3, cv2.LINE_AA)
                        tag = f"ID{tid} was here" if is_before else (f"ID{tid}: EMPTY NOW" if status == "EMPTY" else f"ID{tid}: OCCUPIED")
                        (tw, th), _ = cv2.getTextSize(tag, font, 0.6, 2)
                        tx = int(np.clip(cx - tw // 2, 2, pw - tw - 2))
                        ty = int(np.clip(cy - 34, th + 4, ph - 4))
                        cv2.rectangle(pnl, (tx - 4, ty - th - 6), (tx + tw + 4, ty + 6), (15, 15, 15), -1)
                        cv2.putText(pnl, tag, (tx, ty), font, 0.6, col, 2, cv2.LINE_AA)
                        if (not is_before) and status == "EMPTY" and tid in after_by_id:
                            nx_px = int(after_by_id[tid]["position_norm"][0] * pw)
                            ny_px = int(after_by_id[tid]["position_norm"][1] * ph)
                            if math.hypot(nx_px - cx, ny_px - cy) >= 12.0:
                                cv2.arrowedLine(pnl, (cx, cy), (nx_px, ny_px), (255, 235, 40), 3, cv2.LINE_AA, tipLength=0.2)
                                now_tag = f"ID{tid} NOW HERE"
                                (nw, nh), _ = cv2.getTextSize(now_tag, font, 0.55, 2)
                                ntx = int(np.clip(nx_px - nw // 2, 2, pw - nw - 2))
                                nty = int(np.clip(ny_px - 10, nh + 4, ph - 4))
                                cv2.rectangle(pnl, (ntx - 4, nty - nh - 5), (ntx + nw + 4, nty + 5), (15, 15, 15), -1)
                                cv2.putText(pnl, now_tag, (ntx, nty), font, 0.55, (255, 235, 40), 2, cv2.LINE_AA)

                bar_h = 44
                b_head = np.full((bar_h, b_panel.shape[1], 3), (25, 25, 25), dtype=np.uint8)
                cv2.putText(b_head, f"BEFORE MOVEMENT (started t={inc.start_ts:.1f}s)", (12, 30), font, 0.85, (235, 235, 235), 2, cv2.LINE_AA)
                a_head = np.full((bar_h, a_panel.shape[1], 3), (25, 25, 25), dtype=np.uint8)
                if after_scene_status == "EMPTY":
                    a_title, a_col = "AFTER MOVEMENT | EMPTY NOW", (80, 240, 120)
                elif origin_place_status == "EMPTY":
                    a_title, a_col = "AFTER MOVEMENT | PLACE EMPTY NOW", (80, 240, 120)
                else:
                    a_title, a_col = "AFTER: STILL IN FRAME", (0, 220, 255)
                cv2.putText(a_head, f"{a_title}  (ended t={end_ts:.1f}s)", (12, 30), font, 0.85, a_col, 2, cv2.LINE_AA)

                b_full = np.vstack([b_head, b_panel])
                a_full = np.vstack([a_head, a_panel])
                sep = np.full((b_full.shape[0], 8, 3), (245, 245, 245), dtype=np.uint8)
                top = np.hstack([b_full, sep, a_full])
                foot = np.full((40, top.shape[1], 3), (25, 25, 25), dtype=np.uint8)
                locs = ", ".join(f"ID{o['track_id']} {o['label']}@{o['region']}" for o in after_objects[:4]) or "none"
                foot_txt = f"{self.camera_id} | {inc.event_id} | moved: {', '.join('ID' + str(t) for t in sorted(inc.tracks))} | in frame now: {locs}"
                cv2.putText(foot, foot_txt[:140], (12, 27), font, 0.6, (220, 220, 220), 1, cv2.LINE_AA)
                combined = np.vstack([top, foot])
                ba_path = self.snapshots_dir / f"{self.file_prefix}{inc.event_id}_before_after.jpg"
                cv2.imwrite(str(ba_path), combined, [cv2.IMWRITE_JPEG_QUALITY, 90])
                before_after_snap_str = str(ba_path)
                self.snapshots.append(before_after_snap_str)

        csv_rows: list[dict[str, Any]] = []
        for tid, rec in sorted(inc.tracks.items()):
            primary_dir = rec["directions"].most_common(1)[0][0] if rec["directions"] else "POSE"
            primary_trig = rec["triggers"].most_common(1)[0][0]
            csv_rows.append(
                {
                    "event_id": inc.event_id,
                    "camera_id": self.camera_id,
                    "track_id": tid,
                    "category": rec["category"],
                    "label": rec["label"],
                    "motion_trigger": primary_trig,
                    "prev_camera_id": rec.get("prev_camera_id", ""),
                    "camera_handoff": rec.get("camera_handoff", ""),
                    "start_ts": round(rec["start_ts"], 3),
                    "end_ts": round(rec["end_ts"], 3),
                    "duration_s": round(max(0.0, rec["end_ts"] - rec["start_ts"]), 3),
                    "start_pos_norm": json.dumps(rec["start_pos_norm"]),
                    "end_pos_norm": json.dumps(rec["end_pos_norm"]),
                    "regions_visited": "|".join(rec["regions"]),
                    "primary_direction": primary_dir,
                    "max_speed_px_s": round(rec["max_speed_px_s"], 1),
                    "after_scene_status": after_scene_status,
                    "origin_place_status": origin_place_status,
                    "clip_path": clip_path_str,
                    "before_snapshot_path": before_snap_str,
                    "snapshot_path": snap_path_str,
                    "after_snapshot_path": after_snap_str,
                    "before_after_snapshot_path": before_after_snap_str,
                }
            )
            self.moving_tracks_logged += 1

        self._write_csv_rows(csv_rows)
        self._write_jsonl(
            {
                "event_type": "movement_end",
                "event_id": inc.event_id,
                "camera_id": self.camera_id,
                "start_ts": round(inc.start_ts, 3),
                "end_ts": round(end_ts, 3),
                "duration_s": round(max(0.0, end_ts - inc.start_ts), 3),
                "split_continuation": split_continuation,
                "track_ids": sorted(inc.tracks.keys()),
                "after_scene_status": after_scene_status,
                "origin_place_status": origin_place_status,
                "after_objects": after_objects,
                "clip_path": clip_path_str,
                "before_snapshot_path": before_snap_str,
                "snapshot_path": snap_path_str,
                "after_snapshot_path": after_snap_str,
                "before_after_snapshot_path": before_after_snap_str,
            }
        )

    def process_frame(
        self,
        pkt: FramePacket,
        results: Sequence[TrackMotionResult],
        fps: float = 0.0,
        force_vis: bool = False,
        id_remaps: Optional[dict[int, int]] = None,
        handoffs: Optional[Sequence[dict[str, Any]]] = None,
    ) -> Optional[np.ndarray]:
        """Process one analyzed frame: buffer, annotate, manage alert clips, and emit JSONL/CSV."""
        self.frames_processed += 1
        self.push_raw_frame(pkt)
        if handoffs:
            for ho in handoffs:
                self._write_jsonl(
                    {
                        "type": "camera_handoff",
                        "camera_id": self.camera_id,
                        "wall_time": pkt.wall_time_iso,
                        **ho,
                    }
                )
        if id_remaps and self._incident is not None:
            for old_id, new_id in id_remaps.items():
                old_rec = self._incident.tracks.pop(old_id, None)
                if old_rec is not None:
                    cur_rec = self._incident.tracks.get(new_id)
                    if cur_rec is None:
                        old_rec["track_id"] = new_id
                        self._incident.tracks[new_id] = old_rec
                    else:
                        cur_rec["end_ts"] = max(cur_rec["end_ts"], old_rec["end_ts"])
                        cur_rec["max_speed_px_s"] = max(cur_rec["max_speed_px_s"], old_rec["max_speed_px_s"])
                        if old_rec.get("prev_camera_id") and not cur_rec.get("prev_camera_id"):
                            cur_rec["prev_camera_id"] = old_rec["prev_camera_id"]
                        if old_rec.get("camera_handoff") and not cur_rec.get("camera_handoff"):
                            cur_rec["camera_handoff"] = old_rec["camera_handoff"]
        moving = [r for r in results if r.state == "MOVING"]
        need_vis = force_vis or self.save_annotated_video or bool(moving) or (self._incident is not None)
        vis: Optional[np.ndarray] = None

        if need_vis:
            vis = draw_annotations(
                pkt.frame,
                self.camera_id,
                pkt.timestamp_s,
                results,
                fps=fps or pkt.fps,
                draw_stationary=self.draw_stationary,
            )

        if self.save_annotated_video and vis is not None:
            # Write the annotated video at clip resolution (<= clip_max_width): 2K/4K full-res mp4 encoding kills live FPS.
            ann_frame = self._resize_for_clip(vis)
            if self._annotated_writer is None:
                target_ann = self.annotated_dir / f"{self.file_prefix}{self.camera_id}_annotated.mp4"
                self._annotated_writer, self.annotated_video_path = open_video_writer(
                    target_ann,
                    pkt.fps if not pkt.is_live else self.clip_fps,
                    (int(ann_frame.shape[1]), int(ann_frame.shape[0])),
                )
            self._annotated_writer.write(ann_frame)

        with self._buf_lock:
            self._latest_results = list(results)
            self._latest_fps = float(fps or pkt.fps)

        if moving:
            if self._incident is None:
                self._event_seq += 1
                self.total_incidents += 1
                eid = f"{self.camera_id}_{self._event_seq:05d}"
                assert vis is not None
                max_spd = max(r.speed_px_s for r in moving)
                with self._buf_lock:
                    pre_frames = list(self._pre_buffer)
                    first_ts = float(self._pre_buffer_ts[0]) if self._pre_buffer_ts else float(pkt.timestamp_s)
                before_img = self._decode_buffer_frame(pre_frames[0]) if pre_frames else vis.copy()
                new_inc = _ActiveIncident(
                    event_id=eid,
                    start_ts=pkt.timestamp_s,
                    clip_start_ts=pkt.timestamp_s,
                    last_motion_ts=pkt.timestamp_s,
                    last_log_ts=pkt.timestamp_s,
                    frames=pre_frames,
                    peak_frame=vis.copy(),
                    peak_score=(len(moving), max_spd),
                    before_frame=before_img,
                    after_frame=vis.copy(),
                    after_results=list(results),
                    start_regions={r.region for r in moving},
                    first_frame_ts=first_ts,
                    last_frame_ts=float(pkt.timestamp_s),
                    is_live_clip=bool(pkt.is_live),
                )
                with self._buf_lock:
                    self._incident = new_inc
                self._write_jsonl(
                    {
                        "event_type": "movement_start",
                        "event_id": eid,
                        "camera_id": self.camera_id,
                        "timestamp_s": pkt.timestamp_s,
                        "wall_time_iso": pkt.wall_time_iso,
                        "moving_objects": self._serialize_moving(moving),
                    }
                )

            inc = self._incident
            assert inc is not None and vis is not None
            inc.last_motion_ts = pkt.timestamp_s
            inc.after_frame = vis
            inc.after_results = list(results)
            self._update_incident_tracks(inc, moving, pkt.timestamp_s)
            # On live streams, push_raw_frame already captures smooth 10 FPS clip frames; only append here on offline files or fallback.
            if (not pkt.is_live) or (float(pkt.timestamp_s) - inc.last_frame_ts) >= 0.45:
                enc_vis = self._encode_buffer_frame(vis)
                with self._buf_lock:
                    if self._incident is inc:
                        inc.frames.append(enc_vis)
                        inc.last_frame_ts = max(inc.last_frame_ts, float(pkt.timestamp_s))

            cur_score = (len(moving), max(r.speed_px_s for r in moving))
            if cur_score > inc.peak_score:
                inc.peak_score = cur_score
                inc.peak_frame = vis

            if (pkt.timestamp_s - inc.last_log_ts) >= self.log_update_interval_s:
                inc.last_log_ts = pkt.timestamp_s
                self._write_jsonl(
                    {
                        "event_type": "movement_update",
                        "event_id": inc.event_id,
                        "camera_id": self.camera_id,
                        "timestamp_s": pkt.timestamp_s,
                        "moving_objects": self._serialize_moving(moving),
                    }
                )

            if (pkt.timestamp_s - inc.clip_start_ts) >= self.max_clip_s:
                self._finalize_incident(pkt.timestamp_s, split_continuation=True)
        elif self._incident is not None:
            inc = self._incident
            assert vis is not None
            inc.after_frame = vis
            inc.after_results = list(results)
            if (not pkt.is_live) or (float(pkt.timestamp_s) - inc.last_frame_ts) >= 0.45:
                enc_vis = self._encode_buffer_frame(vis)
                with self._buf_lock:
                    if self._incident is inc:
                        inc.frames.append(enc_vis)
                        inc.last_frame_ts = max(inc.last_frame_ts, float(pkt.timestamp_s))
            if (pkt.timestamp_s - inc.last_motion_ts) >= self.post_event_s:
                self._finalize_incident(pkt.timestamp_s, split_continuation=False)

        return vis

    def close(self) -> dict[str, Any]:
        if self._incident is not None:
            self._finalize_incident(self._incident.last_motion_ts, split_continuation=False)
        if self._annotated_writer is not None:
            self._annotated_writer.release()
            self._annotated_writer = None
        return {
            "camera_id": self.camera_id,
            "frames_processed": self.frames_processed,
            "total_incidents": self.total_incidents,
            "moving_tracks_logged": self.moving_tracks_logged,
            "alert_clips": list(self.alert_clips),
            "snapshots": list(self.snapshots),
            "annotated_video_path": str(self.annotated_video_path) if self.annotated_video_path else None,
        }


# Cell 2: Dynamic Micro-Batched GPUWorker & Multi-GPU Orchestrator
class GPUWorker:
    """Runs dynamic micro-batched inference + per-camera tracking/motion/outputs on one device."""

    def __init__(
        self,
        device: str,
        cameras: Sequence[dict[str, Any]],
        app_cfg: dict[str, Any],
        detector: Optional[BaseDetector] = None,
        file_prefix: str = "",
        show_window: bool = False,
        max_run_seconds: Optional[float] = None,
        display_max_width: int = 960,
        display_max_height: int = 540,
        global_reid: Optional[GlobalReIDRegistry] = None,
        io_lock: Optional[threading.Lock] = None,
        shared_start_mono: Optional[float] = None,
    ) -> None:
        self.device = device
        self.cameras = list(cameras)
        # Prevent OpenCV (12 threads) + PyTorch (8 threads) + 4 StreamReaders from oversubscribing CPU cores & starving GPU
        try:
            cv2.setNumThreads(2)
        except Exception:
            pass
        if str(device).startswith("cuda"):
            try:
                torch.set_num_threads(2)
            except Exception:
                pass
        self.app_cfg = app_cfg
        self.file_prefix = file_prefix
        self.show_window = show_window
        self.max_run_seconds = max_run_seconds
        self.display_max_width = int(display_max_width)
        self.display_max_height = int(display_max_height)
        self.shared_start_mono = shared_start_mono

        det_cfg = app_cfg["detector"]
        self.batch_size = max(1, int(det_cfg.get("batch_size", 4)))
        self.max_batch_wait_s = max(0.001, float(det_cfg.get("max_batch_wait_ms", 20)) / 1000.0)

        if detector is not None:
            self.detector = detector
        else:
            self.detector = DualYoloBatchDetector(
                det_cfg,
                device=device,
                sequential_models=bool(det_cfg.get("sequential_models", False)),
            )

        self.clip_writer = AsyncClipWriter()
        self.io_lock = io_lock or threading.Lock()
        self.out_dir = Path(str(app_cfg["output"].get("output_dir", "outputs")))
        if not self.out_dir.is_absolute():
            self.out_dir = PROJECT_ROOT / self.out_dir
        self.logs_dir = self.out_dir / "logs"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        self.jsonl_path = self.logs_dir / f"{file_prefix}events.jsonl"
        self.csv_path = self.logs_dir / f"{file_prefix}events.csv"

        self.readers: dict[str, StreamReader] = {}
        self.trackers: dict[str, CameraTracker] = {}
        self.analyzers: dict[str, MotionAnalyzer] = {}
        self.outputs: dict[str, CameraOutputManager] = {}

        gpu_idx = int(device.split(":")[1]) if device.startswith("cuda") and ":" in device else 0
        runtime_cfg = app_cfg["runtime"]
        trk_cfg = app_cfg["tracker"]
        reid_cfg = app_cfg.get("reid", {})
        topo_cfg = app_cfg.get("camera_topology", {})
        mot_cfg = app_cfg["motion"]
        out_cfg = app_cfg["output"]
        self.reid_embedder = PersonReIDEmbedder(reid_cfg, device=device) if reid_cfg.get("enabled", False) else None
        if global_reid is None and bool(reid_cfg.get("enabled", False)):
            global_reid = GlobalReIDRegistry(reid_cfg, topo_cfg)
        self.global_reid = global_reid
        if self.reid_embedder is not None:
            print(
                f"[{device}] Person Re-ID: enabled=True, backend={self.reid_embedder.backend}, "
                f"device={self.reid_embedder.device}, cross_cam={self.global_reid is not None and self.global_reid.cross_cam_enabled}"
            )

        for cam in self.cameras:
            cid = str(cam["camera_id"])
            out_mgr = CameraOutputManager(
                camera_id=cid,
                output_cfg=out_cfg,
                clip_writer=self.clip_writer,
                jsonl_path=self.jsonl_path,
                csv_path=self.csv_path,
                io_lock=self.io_lock,
                file_prefix=file_prefix,
                save_annotated_override=cam.get("save_annotated_video"),
            )
            reader = StreamReader(
                camera_id=cid,
                source=cam["source"],
                is_live=cam.get("is_live"),
                decoder=str(cam.get("decoder", "auto")),
                analysis_fps=float(cam.get("analysis_fps", 6.0)),
                gpu_idx=gpu_idx,
                reconnect_delay_s=float(runtime_cfg.get("reconnect_delay_s", 2.0)),
                max_reconnect_delay_s=float(runtime_cfg.get("max_reconnect_delay_s", 30.0)),
                clip_fps=float(out_cfg.get("clip_fps", 10.0)),
                max_frame_width=int(cam.get("max_frame_width", runtime_cfg.get("max_frame_width", 1280))),
                on_raw_frame=out_mgr.push_raw_frame,
            )
            self.outputs[cid] = out_mgr
            self.readers[cid] = reader
            self.trackers[cid] = CameraTracker(
                trk_cfg,
                human_conf=float(det_cfg.get("human_conf", 0.30)),
                vehicle_conf=float(det_cfg.get("vehicle_conf", 0.35)),
                reid_cfg=reid_cfg,
                reid_embedder=self.reid_embedder,
                camera_id=cid,
                global_reid=self.global_reid,
            )
            self.analyzers[cid] = MotionAnalyzer(
                mot_cfg,
                max_age_s=float(trk_cfg.get("max_age_s", 2.0)),
            )

    def _collect_micro_batch(self) -> list[FramePacket]:
        batch: list[FramePacket] = []
        seen_cams: set[str] = set()
        deadline = time.monotonic() + self.max_batch_wait_s
        cam_ids = list(self.readers.keys())
        while len(batch) < self.batch_size:
            got_any = False
            for cid in cam_ids:
                if len(batch) >= self.batch_size:
                    break
                reader = self.readers[cid]
                if reader.is_eof:
                    continue
                pkt = reader.read_for_analysis(timeout_s=0.0)
                if pkt is not None:
                    batch.append(pkt)
                    seen_cams.add(cid)
                    got_any = True
            active_cams = sum(1 for r in self.readers.values() if not r.is_eof)
            if len(batch) >= self.batch_size or (active_cams > 0 and len(seen_cams) >= active_cams):
                break
            if active_cams == 0:
                break
            if time.monotonic() >= deadline:
                break
            if not got_any:
                time.sleep(0.002)
        return batch

    @staticmethod
    def _compose_mosaic(
        tiles_by_cam: dict[str, np.ndarray],
        cam_order: Sequence[str],
        max_w: int,
        max_h: int,
        stream_stats: Optional[dict[str, dict[str, Any]]] = None,
    ) -> np.ndarray:
        n = max(1, len(cam_order))
        cols = math.ceil(math.sqrt(n))
        rows = math.ceil(n / cols)
        cell_w = max(160, (max_w // cols) // 2 * 2)
        cell_h = max(120, (max_h // rows) // 2 * 2)
        canvas = np.full((cell_h * rows, cell_w * cols, 3), (20, 22, 26), dtype=np.uint8)
        for idx, cid in enumerate(cam_order):
            r_idx, c_idx = divmod(idx, cols)
            y0, x0 = r_idx * cell_h, c_idx * cell_w
            tile = tiles_by_cam.get(cid)
            if tile is None:
                st = (stream_stats or {}).get(cid, {})
                err = str(st.get("last_error") or "").strip()
                rc = int(st.get("reconnect_count", 0))
                status_lbl = f"Connecting {cid}..." if rc == 0 else f"Reconnecting {cid} (#{rc})..."
                cv2.putText(
                    canvas,
                    status_lbl,
                    (x0 + 18, y0 + cell_h // 2 - (12 if err else 0)),
                    cv2.FONT_HERSHEY_SIMPLEX,
                    0.62,
                    (195, 200, 210),
                    2,
                    cv2.LINE_AA,
                )
                if err:
                    cv2.putText(
                        canvas,
                        err[:52],
                        (x0 + 18, y0 + cell_h // 2 + 18),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.45,
                        (90, 140, 245),
                        1,
                        cv2.LINE_AA,
                    )
            else:
                resized = cv2.resize(tile, (cell_w, cell_h), interpolation=cv2.INTER_LINEAR)
                canvas[y0 : y0 + cell_h, x0 : x0 + cell_w] = resized
            cv2.rectangle(canvas, (x0, y0), (x0 + cell_w - 1, y0 + cell_h - 1), (60, 65, 75), 1)
        return canvas

    def run(self) -> dict[str, Any]:
        shared_mono = time.monotonic() if self.shared_start_mono is None else float(self.shared_start_mono)
        for reader in self.readers.values():
            reader.start(shared_start_mono=shared_mono)

        t_start = shared_mono
        t_prev_cycle = time.perf_counter()
        total_batches = 0
        total_frames = 0
        ema_fps = 0.0
        user_quit = False
        opened_windows: set[str] = set()
        ordered_cids = list(self.readers.keys())
        latest_tiles: dict[str, np.ndarray] = {}
        multi_cam = len(ordered_cids) > 1

        def _fit_display_frame(img: np.ndarray) -> tuple[np.ndarray, int, int]:
            h_i, w_i = img.shape[:2]
            scale = min(
                1.0,
                self.display_max_width / max(1, w_i),
                self.display_max_height / max(1, h_i),
            )
            if scale < 1.0:
                nw = max(2, int(round(w_i * scale)))
                nh = max(2, int(round(h_i * scale)))
                return cv2.resize(img, (nw, nh)), nw, nh
            return img, w_i, h_i

        def _refresh_mosaic_window() -> bool:
            s_stats = {cid: r.stats() for cid, r in self.readers.items()}
            mosaic = self._compose_mosaic(
                latest_tiles,
                ordered_cids,
                self.display_max_width,
                self.display_max_height,
                stream_stats=s_stats,
            )
            win_name = "CCTV Multi-Cam Monitor (press 'q' to quit)"
            if win_name not in opened_windows:
                cv2.namedWindow(win_name, cv2.WINDOW_NORMAL)
                cv2.resizeWindow(win_name, mosaic.shape[1], mosaic.shape[0])
                opened_windows.add(win_name)
            cv2.imshow(win_name, mosaic)
            return (cv2.waitKey(1) & 0xFF) == ord("q")

        has_live = any(r.is_live for r in self.readers.values())
        use_decoupled_display = bool(self.show_window and has_live)
        disp_lock = threading.Lock()
        latest_motion: dict[str, list[TrackMotionResult]] = {cid: [] for cid in ordered_cids}
        motion_ver: dict[str, int] = {cid: 0 for cid in ordered_cids}
        stop_infer = threading.Event()
        infer_exc: list[BaseException] = []

        def _run_inference_loop() -> None:
            nonlocal t_prev_cycle, total_batches, total_frames, ema_fps, user_quit
            try:
                while not stop_infer.is_set() and not user_quit:
                    if self.max_run_seconds is not None and (time.monotonic() - t_start) >= self.max_run_seconds:
                        stop_infer.set()
                        break
                    if all(r.is_eof for r in self.readers.values()):
                        stop_infer.set()
                        break

                    batch = self._collect_micro_batch()
                    if not batch:
                        time.sleep(0.005)
                        continue

                    batch_dets = self.detector.predict_batch([p.frame for p in batch])
                    now_cycle = time.perf_counter()
                    dt_cycle = max(0.005, now_cycle - t_prev_cycle)
                    t_prev_cycle = now_cycle
                    inst_fps = len(batch) / dt_cycle
                    ema_fps = inst_fps if ema_fps == 0.0 else (0.8 * ema_fps + 0.2 * inst_fps)
                    total_batches += 1
                    total_frames += len(batch)

                    for pkt, dets in zip(batch, batch_dets):
                        cid = pkt.camera_id
                        tracks = self.trackers[cid].update(dets, pkt.timestamp_s, frame=pkt.frame)
                        remaps = self.trackers[cid].last_id_remaps
                        handoffs = self.trackers[cid].last_handoffs
                        motion_res = self.analyzers[cid].update(
                            tracks, (pkt.height, pkt.width), pkt.timestamp_s, id_remaps=remaps
                        )
                        if self.global_reid is not None:
                            self.global_reid.update_motion_context(cid, motion_res, pkt.timestamp_s)
                        self.outputs[cid].process_frame(
                            pkt,
                            motion_res,
                            fps=ema_fps,
                            force_vis=False,
                            id_remaps=remaps,
                            handoffs=handoffs,
                        )
                        with disp_lock:
                            latest_motion[cid] = list(motion_res)
                            motion_ver[cid] += 1
            except BaseException as exc:
                infer_exc.append(exc)
                stop_infer.set()

        infer_thread: Optional[threading.Thread] = None
        try:
            if use_decoupled_display:
                # Decoupled real-time monitor: GPU AI runs asynchronously in infer_thread while the main thread
                # renders smooth ~20 FPS live RTSP video overlaid with the latest AI boxes/IDs (zero display freeze!).
                infer_thread = threading.Thread(target=_run_inference_loop, name=f"GPUInfer-{self.device}", daemon=True)
                infer_thread.start()
                draw_stat = bool(self.app_cfg.get("output", {}).get("draw_stationary", True))
                pose_kpt_c = float(self.app_cfg.get("motion", {}).get("pose_keypoint_conf", 0.30))
                target_disp_dt = 0.083  # ~12 FPS smooth live display (matches NVDEC rate & saves ~65% display CPU!)
                last_drawn_key: dict[str, tuple[int, int]] = {}
                while not user_quit and not stop_infer.is_set():
                    t_disp_start = time.perf_counter()
                    if self.max_run_seconds is not None and (time.monotonic() - t_start) >= self.max_run_seconds:
                        break
                    with disp_lock:
                        cur_fps = ema_fps
                        cur_motion = {cid: latest_motion[cid] for cid in ordered_cids}
                        cur_ver = {cid: motion_ver[cid] for cid in ordered_cids}
                    any_updated = False
                    for cid in ordered_cids:
                        lpkt = self.readers[cid].peek_latest_packet()
                        if lpkt is not None:
                            dkey = (lpkt.frame_idx, cur_ver[cid])
                            if last_drawn_key.get(cid) != dkey:
                                last_drawn_key[cid] = dkey
                                latest_tiles[cid] = draw_annotations(
                                    lpkt.frame,
                                    cid,
                                    lpkt.timestamp_s,
                                    cur_motion[cid],
                                    fps=cur_fps,
                                    draw_stationary=draw_stat,
                                    pose_kpt_conf=pose_kpt_c,
                                )
                                any_updated = True
                    if multi_cam:
                        if any_updated or not opened_windows:
                            if _refresh_mosaic_window():
                                user_quit = True
                                break
                        elif (cv2.waitKey(1) & 0xFF) == ord("q"):
                            user_quit = True
                            break
                    elif ordered_cids[0] in latest_tiles:
                        cid0 = ordered_cids[0]
                        win_name = f"CCTV Motion - {cid0} (press 'q' to quit)"
                        disp_img, dw, dh = _fit_display_frame(latest_tiles[cid0])
                        if win_name not in opened_windows:
                            cv2.namedWindow(win_name, cv2.WINDOW_NORMAL)
                            cv2.resizeWindow(win_name, dw, dh)
                            opened_windows.add(win_name)
                        cv2.imshow(win_name, disp_img)
                        if (cv2.waitKey(1) & 0xFF) == ord("q"):
                            user_quit = True
                            break
                    else:
                        if (cv2.waitKey(1) & 0xFF) == ord("q"):
                            user_quit = True
                            break
                    rem_s = target_disp_dt - (time.perf_counter() - t_disp_start)
                    if rem_s > 0.002:
                        time.sleep(rem_s)
                stop_infer.set()
                if infer_thread is not None:
                    infer_thread.join(timeout=5.0)
                if infer_exc:
                    raise infer_exc[0]
            else:
                if self.show_window and multi_cam:
                    if _refresh_mosaic_window():
                        user_quit = True
                while not user_quit:
                    if self.max_run_seconds is not None and (time.monotonic() - t_start) >= self.max_run_seconds:
                        break
                    if all(r.is_eof for r in self.readers.values()):
                        break

                    batch = self._collect_micro_batch()
                    if not batch:
                        if self.show_window:
                            if multi_cam:
                                if _refresh_mosaic_window():
                                    break
                            elif (cv2.waitKey(1) & 0xFF) == ord("q"):
                                break
                        time.sleep(0.005)
                        continue

                    batch_dets = self.detector.predict_batch([p.frame for p in batch])
                    now_cycle = time.perf_counter()
                    dt_cycle = max(0.005, now_cycle - t_prev_cycle)
                    t_prev_cycle = now_cycle
                    inst_fps = len(batch) / dt_cycle
                    ema_fps = inst_fps if ema_fps == 0.0 else (0.8 * ema_fps + 0.2 * inst_fps)
                    total_batches += 1
                    total_frames += len(batch)

                    for pkt, dets in zip(batch, batch_dets):
                        cid = pkt.camera_id
                        tracks = self.trackers[cid].update(dets, pkt.timestamp_s, frame=pkt.frame)
                        remaps = self.trackers[cid].last_id_remaps
                        handoffs = self.trackers[cid].last_handoffs
                        motion_res = self.analyzers[cid].update(
                            tracks, (pkt.height, pkt.width), pkt.timestamp_s, id_remaps=remaps
                        )
                        if self.global_reid is not None:
                            self.global_reid.update_motion_context(cid, motion_res, pkt.timestamp_s)
                        vis = self.outputs[cid].process_frame(
                            pkt,
                            motion_res,
                            fps=ema_fps,
                            force_vis=self.show_window,
                            id_remaps=remaps,
                            handoffs=handoffs,
                        )

                        if self.show_window and vis is not None:
                            if multi_cam:
                                latest_tiles[cid] = vis
                            else:
                                win_name = f"CCTV Motion - {cid} (press 'q' to quit)"
                                disp_img, dw, dh = _fit_display_frame(vis)
                                if win_name not in opened_windows:
                                    cv2.namedWindow(win_name, cv2.WINDOW_NORMAL)
                                    cv2.resizeWindow(win_name, dw, dh)
                                    opened_windows.add(win_name)
                                cv2.imshow(win_name, disp_img)
                                if (cv2.waitKey(1) & 0xFF) == ord("q"):
                                    user_quit = True
                                    break

                    if self.show_window and multi_cam and not user_quit:
                        if _refresh_mosaic_window():
                            user_quit = True

                    if user_quit:
                        break
        except KeyboardInterrupt:
            stop_infer.set()
            if infer_thread is not None:
                infer_thread.join(timeout=3.0)
            print("Interrupted by user; flushing clips and logs...")
        finally:
            if self.show_window:
                cv2.destroyAllWindows()
            for reader in self.readers.values():
                reader.stop()
            cam_summaries = {cid: mgr.close() for cid, mgr in self.outputs.items()}
            stream_stats = {cid: r.stats() for cid, r in self.readers.items()}
            self.clip_writer.close()
            if self.reid_embedder is not None:
                self.reid_embedder.close()
            if hasattr(self.detector, "close"):
                self.detector.close()

        return {
            "device": self.device,
            "elapsed_s": round(time.monotonic() - t_start, 2),
            "total_batches": total_batches,
            "total_frames": total_frames,
            "avg_throughput_fps": round(total_frames / max(1e-3, time.monotonic() - t_start), 2),
            "cameras": cam_summaries,
            "streams": stream_stats,
            "tracker_stats": {cid: trk.stats() for cid, trk in self.trackers.items()},
            "written_clips": list(self.clip_writer.written_clips),
            "global_reid": self.global_reid.summary() if self.global_reid is not None else None,
        }


class MultiGPUOrchestrator:
    """Assigns cameras across configured GPUs and runs GPUWorker(s) with shared cross-camera Re-ID context."""

    @staticmethod
    def normalize_cameras(
        cameras: Sequence[Any],
        default_fps: Optional[float] = None,
        default_max_w: Optional[int] = None,
        default_save_ann: Optional[bool] = None,
    ) -> list[dict[str, Any]]:
        """Accept any list of RTSP/file URL strings or camera dicts (1..N cameras), auto-assigning cam_01..cam_N."""
        normalized: list[dict[str, Any]] = []
        used_ids: set[str] = set()
        next_idx = 1
        for item in cameras:
            if isinstance(item, (str, int)):
                src_str = str(item).strip()
                if not src_str:
                    continue
                while f"cam_{next_idx:02d}" in used_ids:
                    next_idx += 1
                cid = f"cam_{next_idx:02d}"
                used_ids.add(cid)
                next_idx += 1
                cam_d: dict[str, Any] = {"camera_id": cid, "source": src_str, "decoder": "auto"}
            elif isinstance(item, dict):
                raw_src = item.get("source", "")
                src_str = str(raw_src).strip() if raw_src is not None else ""
                if not src_str:
                    continue
                raw_cid = str(item.get("camera_id", "")).strip()
                if not raw_cid or raw_cid in used_ids:
                    while f"cam_{next_idx:02d}" in used_ids:
                        next_idx += 1
                    cid = f"cam_{next_idx:02d}"
                    next_idx += 1
                else:
                    cid = raw_cid
                used_ids.add(cid)
                cam_d = dict(item)
                cam_d["camera_id"] = cid
                cam_d["source"] = src_str
                cam_d.setdefault("decoder", "auto")
            else:
                continue
            if default_fps is not None and "analysis_fps" not in cam_d:
                cam_d["analysis_fps"] = float(default_fps)
            if default_max_w is not None and "max_frame_width" not in cam_d:
                cam_d["max_frame_width"] = int(default_max_w)
            if default_save_ann is not None and "save_annotated_video" not in cam_d:
                cam_d["save_annotated_video"] = bool(default_save_ann)
            normalized.append(cam_d)
        return normalized

    @staticmethod
    def auto_scale_config(
        app_cfg: dict[str, Any],
        num_cameras: int,
        devices: Optional[Sequence[str]] = None,
        batch_size: int | str = "auto",
        analysis_fps: float | str = "auto",
        pose_every_n_frames: int | str = "auto",
        max_frame_width: int | str = "auto",
        save_annotated_video: bool | str = "auto",
        display_max_width: int | str = "auto",
        display_max_height: int | str = "auto",
    ) -> dict[str, Any]:
        """Automatically compute batch_size, FPS, pose stride, frame width, gallery capacity, and display mosaic size for 1..N cameras."""
        n_cams = max(1, int(num_cameras))
        devs = list(devices) if devices else resolve_devices(
            app_cfg.get("runtime", {}).get("gpu_ids", []),
            bool(app_cfg.get("runtime", {}).get("force_cpu", False)),
        )
        n_gpus = max(1, len(devs))
        cams_per_gpu = math.ceil(n_cams / n_gpus)
        vram_gb = 4.0
        if torch.cuda.is_available() and any(str(d).startswith("cuda") for d in devs):
            try:
                first_cuda = next(d for d in devs if str(d).startswith("cuda"))
                g_idx = int(first_cuda.split(":")[1]) if ":" in first_cuda else 0
                vram_gb = torch.cuda.get_device_properties(g_idx).total_memory / (1024**3)
            except Exception:
                vram_gb = 4.0

        max_batch_hw = 16 if vram_gb >= 16.0 else (8 if vram_gb >= 8.0 else 4)
        eff_batch = min(max_batch_hw, cams_per_gpu) if batch_size == "auto" else int(batch_size)
        if analysis_fps == "auto":
            if cams_per_gpu <= 1:
                eff_fps = 12.0
            elif cams_per_gpu <= 2:
                eff_fps = 8.0
            elif cams_per_gpu <= 4:
                eff_fps = 6.0
            elif cams_per_gpu <= 8:
                eff_fps = 5.0 if vram_gb >= 8.0 else 4.0
            else:
                eff_fps = 6.0 if vram_gb >= 16.0 else 3.0
        else:
            eff_fps = float(analysis_fps)

        if pose_every_n_frames == "auto":
            if vram_gb >= 16.0:
                eff_pose_stride = 1 if cams_per_gpu <= 8 else 2
            elif cams_per_gpu <= 2:
                eff_pose_stride = 2
            elif cams_per_gpu <= 4:
                eff_pose_stride = 8
            else:
                eff_pose_stride = 8
        else:
            eff_pose_stride = int(pose_every_n_frames)

        if max_frame_width == "auto":
            eff_max_w = 1280 if cams_per_gpu <= 4 else (960 if cams_per_gpu <= 8 else 768)
        else:
            eff_max_w = int(max_frame_width)

        eff_save_ann = (n_cams <= 2) if save_annotated_video == "auto" else bool(save_annotated_video)
        if display_max_width == "auto":
            eff_disp_w = 960 if n_cams == 1 else (1280 if n_cams <= 4 else (1600 if n_cams <= 9 else 1920))
        else:
            eff_disp_w = int(display_max_width)
        if display_max_height == "auto":
            eff_disp_h = 540 if n_cams == 1 else (720 if n_cams <= 4 else (900 if n_cams <= 9 else 1080))
        else:
            eff_disp_h = int(display_max_height)

        eff_gallery_ids = max(int(app_cfg.get("reid", {}).get("max_gallery_ids", 200)), 75 * n_cams)
        eff_imgsz = 512 if (vram_gb < 8.0 and cams_per_gpu >= 3) else int(app_cfg.get("detector", {}).get("imgsz", 640))
        app_cfg["detector"]["batch_size"] = eff_batch
        app_cfg["detector"]["pose_every_n_frames"] = eff_pose_stride
        app_cfg["detector"]["imgsz"] = eff_imgsz
        app_cfg["runtime"]["max_frame_width"] = eff_max_w
        app_cfg["output"]["save_annotated_video"] = eff_save_ann
        app_cfg.setdefault("reid", {})["max_gallery_ids"] = eff_gallery_ids
        return {
            "num_cameras": n_cams,
            "num_gpus": n_gpus,
            "cams_per_gpu": cams_per_gpu,
            "vram_gb": round(vram_gb, 1),
            "batch_size": eff_batch,
            "analysis_fps": eff_fps,
            "pose_every_n_frames": eff_pose_stride,
            "imgsz": eff_imgsz,
            "max_frame_width": eff_max_w,
            "save_annotated_video": eff_save_ann,
            "max_gallery_ids": eff_gallery_ids,
            "display_max_width": eff_disp_w,
            "display_max_height": eff_disp_h,
        }

    @staticmethod
    def assign_shards(
        cameras: Sequence[dict[str, Any]],
        devices: Sequence[str],
    ) -> dict[str, list[dict[str, Any]]]:
        shards: dict[str, list[dict[str, Any]]] = {d: [] for d in devices}
        rr_idx = 0
        for cam in cameras:
            pinned_gpu = cam.get("gpu_id")
            if pinned_gpu is not None and f"cuda:{pinned_gpu}" in shards:
                shards[f"cuda:{pinned_gpu}"].append(dict(cam))
            else:
                target = devices[rr_idx % len(devices)]
                shards[target].append(dict(cam))
                rr_idx += 1
        return {d: cams for d, cams in shards.items() if cams}

    @staticmethod
    def run_all(
        app_cfg: dict[str, Any],
        cameras: Optional[Sequence[Any]] = None,
        detector: Optional[BaseDetector] = None,
        file_prefix: str = "",
        show_window: bool = False,
        max_run_seconds: Optional[float] = None,
        display_max_width: int = 960,
        display_max_height: int = 540,
    ) -> dict[str, Any]:
        devices = resolve_devices(
            app_cfg["runtime"].get("gpu_ids", []),
            bool(app_cfg["runtime"].get("force_cpu", False)),
        )
        raw_cams = list(cameras) if cameras is not None else list(app_cfg["cameras"])
        cam_list = MultiGPUOrchestrator.normalize_cameras(
            raw_cams,
            default_fps=float(app_cfg.get("runtime", {}).get("analysis_fps", 6.0)),
            default_max_w=int(app_cfg.get("runtime", {}).get("max_frame_width", 1280)),
            default_save_ann=bool(app_cfg.get("output", {}).get("save_annotated_video", False)),
        )
        app_cfg.setdefault("reid", {})["max_gallery_ids"] = max(
            int(app_cfg.get("reid", {}).get("max_gallery_ids", 200)),
            75 * max(1, len(cam_list)),
        )
        shards = MultiGPUOrchestrator.assign_shards(cam_list, devices)
        reid_cfg = app_cfg.get("reid", {})
        topo_cfg = app_cfg.get("camera_topology", {})
        shared_reid = (
            GlobalReIDRegistry(reid_cfg, topo_cfg)
            if bool(reid_cfg.get("enabled", False))
            else None
        )
        shared_io_lock = threading.Lock()
        shared_start_mono = time.monotonic()

        def _run_shard(dev: str, shard_cams: list[dict[str, Any]], shard_show: bool) -> dict[str, Any]:
            worker = GPUWorker(
                device=dev,
                cameras=shard_cams,
                app_cfg=app_cfg,
                detector=detector,
                file_prefix=file_prefix,
                show_window=shard_show,
                max_run_seconds=max_run_seconds,
                display_max_width=display_max_width,
                display_max_height=display_max_height,
                global_reid=shared_reid,
                io_lock=shared_io_lock,
                shared_start_mono=shared_start_mono,
            )
            return worker.run()

        summaries: dict[str, Any] = {}
        if len(shards) <= 1:
            for dev, shard_cams in shards.items():
                summaries[dev] = _run_shard(dev, shard_cams, show_window)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(shards)) as pool:
                futs = {
                    pool.submit(_run_shard, dev, shard_cams, show_window if idx == 0 else False): dev
                    for idx, (dev, shard_cams) in enumerate(shards.items())
                }
                for fut, dev in futs.items():
                    summaries[dev] = fut.result()

        return {
            "devices": list(shards.keys()),
            "workers": summaries,
            "global_reid": shared_reid.summary() if shared_reid is not None else None,
        }

    @staticmethod
    def run_single_device(
        app_cfg: dict[str, Any],
        cameras: Optional[Sequence[dict[str, Any]]] = None,
        detector: Optional[BaseDetector] = None,
        file_prefix: str = "",
        show_window: bool = False,
        max_run_seconds: Optional[float] = None,
        display_max_width: int = 960,
        display_max_height: int = 540,
    ) -> dict[str, Any]:
        return MultiGPUOrchestrator.run_all(
            app_cfg=app_cfg,
            cameras=cameras,
            detector=detector,
            file_prefix=file_prefix,
            show_window=show_window,
            max_run_seconds=max_run_seconds,
            display_max_width=display_max_width,
            display_max_height=display_max_height,
        )
