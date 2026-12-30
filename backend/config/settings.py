from pathlib import Path
import os
import shutil
import sys
from dotenv import load_dotenv

# -----------------------------
# Base Directory
# -----------------------------
BASE_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BASE_DIR.parent

# -----------------------------
# Load Environment Variables (backend/.env only)
# -----------------------------
load_dotenv(dotenv_path=BASE_DIR / ".env")


def _env_list(key: str, default: str = "") -> list[str]:
    """Read comma-separated list from .env."""
    value = os.getenv(key, default).strip()
    return [v.strip() for v in value.split(",") if v.strip()]


# Dev fallback hosts so DisallowedHost is avoided even if .env is missing or ALLOWED_HOSTS empty
_DEFAULT_DEV_HOSTS = ["127.0.0.1", "localhost",
                      "127.0.0.1:8000", "localhost:8000"]

# -----------------------------
# Security Settings
# -----------------------------
_TRUTHY = frozenset({"true", "1", "yes", "on"})


def _env_bool(key: str, default: str = "False") -> bool:
    return os.getenv(key, default).strip().lower() in _TRUTHY


# Parsed once; everything below uses DEBUG (it used to be read twice, two different ways).
DEBUG = _env_bool("DEBUG")

_DEV_SECRET_KEY = "dev-secret-key-do-not-use-in-production"
_SECRET_KEY = (os.getenv("SECRET_KEY") or "").strip()
_is_dev_key = _SECRET_KEY == _DEV_SECRET_KEY or _SECRET_KEY.startswith("django-insecure-")
if not _SECRET_KEY and DEBUG:
    # Dev-only default, only when DEBUG is explicitly enabled.
    _SECRET_KEY = _DEV_SECRET_KEY
elif not DEBUG and (not _SECRET_KEY or _is_dev_key):
    from django.core.exceptions import ImproperlyConfigured

    raise ImproperlyConfigured(
        "SECRET_KEY is missing or is a development key while DEBUG is off. Set a long random "
        "SECRET_KEY in backend/.env, e.g. the output of: "
        'python -c "import secrets; print(secrets.token_urlsafe(64))"'
    )
elif not DEBUG and len(_SECRET_KEY) < 32:
    # Weak but present: refusing to start would take the site down, so shout instead.
    # Rotating SECRET_KEY logs every user out and invalidates signed links (view passes).
    import logging as _logging

    _logging.getLogger("config.settings").critical(
        "SECRET_KEY is only %d characters long. Replace it with a long random value "
        "(python -c \"import secrets; print(secrets.token_urlsafe(64))\").",
        len(_SECRET_KEY),
    )
SECRET_KEY = _SECRET_KEY
ALLOWED_HOSTS = _env_list("ALLOWED_HOSTS") or []
# In debug/development, allow LAN/IP access without frequent ALLOWED_HOSTS edits.
if DEBUG:
    ALLOWED_HOSTS = ["*"]

# HTTPS. nginx terminates TLS and must send "X-Forwarded-Proto $scheme" so Django
# knows the request was secure (needed for Secure cookies on the login cookie).
if os.getenv("TRUST_X_FORWARDED_PROTO", "False").lower() in ("true", "1", "yes"):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
# HTTPS_ONLY=True once every user opens the site over https: redirects http,
# sends cookies only over https and tells browsers to stay on https (HSTS).
HTTPS_ONLY = os.getenv("HTTPS_ONLY", "False").lower() in ("true", "1", "yes")
SECURE_SSL_REDIRECT = HTTPS_ONLY
SESSION_COOKIE_SECURE = HTTPS_ONLY
CSRF_COOKIE_SECURE = HTTPS_ONLY
# Start small (e.g. 3600) and raise to 31536000 when https is known to work: browsers remember it.
SECURE_HSTS_SECONDS = int(os.getenv("SECURE_HSTS_SECONDS", "0")) if HTTPS_ONLY else 0
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"

# -----------------------------
# Installed Apps
# -----------------------------
INSTALLED_APPS = [
    # Django Default Apps
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    'django_filters',  # Add this line


    # Third-party
    "corsheaders",
    "rest_framework",
    "rest_framework.authtoken",

    # Local apps
    "users",
    "visitors",
    'logs',
      "seizure_management",
    "detentions",
    "cameras",
    "warehouse",
    "ml.apps.MlConfig",
    "person_journey.apps.PersonJourneyConfig",
    "object_tracking.apps.ObjectTrackingConfig",
    "recognition.apps.RecognitionConfig",
    "ops_central.apps.OpsCentralConfig",
    "gps_tracking.apps.GpsTrackingConfig",
    "video_recovery.apps.VideoRecoveryConfig",
    "camera_health.apps.CameraHealthConfig",
    "realtime.apps.RealtimeConfig",
    "infrastructure_monitoring.apps.InfrastructureMonitoringConfig",
    "voice_agent.apps.VoiceAgentConfig",
    "requests_support.apps.RequestsSupportConfig",
    "city_sync.apps.CitySyncConfig",
    "employee_monitoring.apps.EmployeeMonitoringConfig",
    "identity.apps.IdentityConfig",
]

# -----------------------------
# Employee monitoring
# -----------------------------
# Deployment-wide switch; when off, the monitoring API returns 501 so the app shows a clear
# "not available" state. Call metadata/recordings only ever come from an approved telephony
# source — the app never captures call audio or call logs from the handset.
EMPLOYEE_MONITORING_ENABLED = os.getenv("EMPLOYEE_MONITORING_ENABLED", "False").lower() in ("true", "1", "yes")
TEKEYE_DEPLOYMENT_ID = os.getenv("TEKEYE_DEPLOYMENT_ID", "").strip()
MONITORING_RETENTION_DAYS = int(os.getenv("MONITORING_RETENTION_DAYS", "0") or "0")
# Private directory for ingested call-audio files (never under public MEDIA_ROOT).
MONITORING_RECORDING_ROOT = os.getenv(
    "MONITORING_RECORDING_ROOT", os.path.join(BASE_DIR, "private_media", "monitoring")
)

# -----------------------------
# Middleware
# -----------------------------
MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",  # Must be first
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # for Logs
    'logs.middleware.ActivityLogMiddleware',
]

# -----------------------------
# CORS Settings
# -----------------------------
# The frontend reaches /api on its own origin (nginx / Vite proxy), so other
# websites must not call the API with a user's credentials. Opt in per origin.
CORS_ALLOW_ALL_ORIGINS = os.getenv("CORS_ALLOW_ALL_ORIGINS", "False") == "True"
if not CORS_ALLOW_ALL_ORIGINS:
    CORS_ALLOWED_ORIGINS = _env_list("CORS_ALLOWED_ORIGINS")
CORS_ALLOW_CREDENTIALS = True
CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "origin",
    "user-agent",
    "x-requested-with",
]
CORS_EXPOSE_HEADERS = ["Content-Type", "Authorization"]

# -----------------------------
# URL & Templates
# -----------------------------
ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# -----------------------------
# Database
# -----------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST", "localhost"),
        "PORT": os.getenv("DB_PORT", "5432"),
        "CONN_MAX_AGE": int(os.getenv("DB_CONN_MAX_AGE", "0")),
        "CONN_HEALTH_CHECKS": True,
    }
}

# Guard: runserver spawns a new thread per request, so persistent connections
# (CONN_MAX_AGE > 0) are never reused or closed and pile up until Postgres hits
# max_connections — every page then 500s. Only keep connections open under a
# real app server (gunicorn/uvicorn/daphne) with a fixed worker pool.
if len(sys.argv) > 1 and sys.argv[1] == "runserver":
    DATABASES["default"]["CONN_MAX_AGE"] = 0

# -----------------------------
# REST Framework
# -----------------------------
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "users.token_auth.ExpiringTokenAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
}

# -----------------------------
# Auth
# -----------------------------
AUTH_USER_MODEL = "users.User"

# API tokens expire this many hours after login (0 = never). See users/token_auth.py.
TOKEN_TTL_HOURS = float(os.getenv("TOKEN_TTL_HOURS", "24"))
# Service accounts whose tokens are saved on other servers (Ops Central) never expire.
TOKEN_NO_EXPIRY_USERS = _env_list("TOKEN_NO_EXPIRY_USERS")
# Lock a username out of login for LOGIN_LOCKOUT_MINUTES after this many wrong passwords.
LOGIN_MAX_FAILURES = int(os.getenv("LOGIN_MAX_FAILURES", "5"))
LOGIN_LOCKOUT_MINUTES = int(os.getenv("LOGIN_LOCKOUT_MINUTES", "15"))
# Ceiling for one username across all IPs (guessing spread over many machines).
LOGIN_MAX_FAILURES_TOTAL = int(os.getenv("LOGIN_MAX_FAILURES_TOTAL", "50"))

# Activity log retention for `manage.py purge_activity_logs` (run it daily).
ACTIVITY_LOG_RETENTION_DAYS = int(os.getenv("ACTIVITY_LOG_RETENTION_DAYS", "90"))
MOBILE_EVENT_RECEIPT_RETENTION_DAYS = int(os.getenv("MOBILE_EVENT_RECEIPT_RETENTION_DAYS", "30"))
# Optional local MaxMind GeoLite2 folder for activity-log country/city (no network lookups).
GEOIP_PATH = os.getenv("GEOIP_PATH", "").strip() or None

CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    # Wrong-password counts must be shared by every gunicorn worker, so they live on disk.
    "login_guard": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": os.getenv("LOGIN_GUARD_CACHE_DIR", str(BASE_DIR / ".cache" / "login_guard")),
    },
    # Who is watching the All Cities wall (ops_central/wall_lock.py) — shared by all workers.
    "wall_lock": {
        "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
        "LOCATION": os.getenv("WALL_LOCK_CACHE_DIR", str(BASE_DIR / ".cache" / "wall_lock")),
    },
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# -----------------------------
# Internationalization
# -----------------------------
LANGUAGE_CODE = "en-us"
TIME_ZONE = 'Asia/Karachi'
USE_I18N = True
USE_TZ = True

# -----------------------------
# Static & Media
# -----------------------------
STATIC_URL = "/static/"
MEDIA_URL = "/media/"
MEDIA_ROOT = os.path.join(BASE_DIR, "media")
# /media/ serves images, video and audio inline; everything else downloads. True also
# shows PDFs inline (HR document preview iframe), without the CSP sandbox header.
MEDIA_INLINE_PDF = _env_bool("MEDIA_INLINE_PDF")

# File upload settings for detention memo uploads (photos, documents, videos).
# Note: These are for Django — nginx has a separate client_max_body_size limit.
# Default Django limits are 2.5MB for file and 2.5MB for form data.
# We increase both to 100MB to handle large image uploads that will be compressed.
# Large CCTV recordings (up to 1 hour) are streamed to disk, not held in RAM.
FILE_UPLOAD_MAX_MEMORY_SIZE = int(
    os.getenv("FILE_UPLOAD_MAX_MEMORY_SIZE", str(8 * 1024 * 1024)))  # 8MB
# Form/JSON body only (uploaded files are streamed to disk and not counted). Big enough
# for sync media chunks and base64 webcam images; an 8GB body would fill the RAM.
DATA_UPLOAD_MAX_MEMORY_SIZE = int(
    os.getenv("DATA_UPLOAD_MAX_MEMORY_SIZE", str(64 * 1024 * 1024)))  # 64MB

# Images are automatically compressed on the backend before storage
# This reduces stored file sizes significantly (typically 70-85% reduction)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

def _ffmpeg_ok(path: str | Path) -> bool:
    p = Path(path)
    if not p.is_file():
        return False
    if sys.platform == "win32":
        return True
    return os.access(p, os.X_OK)


def _resolve_ffmpeg_path() -> str:
    """Resolve ffmpeg: bundled (OS-specific), .env, then PATH."""
    bundled_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    bundled = PROJECT_ROOT / "tools" / "ffmpeg" / "bin" / bundled_name
    if _ffmpeg_ok(bundled):
        return str(bundled)
    custom = os.getenv("FFMPEG_PATH", "").strip()
    if custom and _ffmpeg_ok(custom):
        return custom
    on_path = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if on_path:
        return on_path
    extras = [
        Path(r"C:\ffmpeg\bin") / bundled_name,
        Path(r"C:\Program Files\ffmpeg\bin") / bundled_name,
        Path(r"C:\ProgramData\chocolatey\bin") / bundled_name,
    ]
    for extra in extras:
        if _ffmpeg_ok(extra):
            return str(extra)
    return ""


FFMPEG_PATH = _resolve_ffmpeg_path()

# -----------------------------
# CIIS voice agent ("Hello Customs")
# -----------------------------
# anthropic (Claude API; needs ANTHROPIC_API_KEY) or ollama (fully on-prem LLM)
VOICE_AGENT_PROVIDER = os.getenv("VOICE_AGENT_PROVIDER", "anthropic").strip().lower()
VOICE_AGENT_MODEL = os.getenv("VOICE_AGENT_MODEL", "claude-opus-5").strip()
# low keeps spoken replies fast; raise to medium/high for harder investigations
VOICE_AGENT_EFFORT = os.getenv("VOICE_AGENT_EFFORT", "low").strip()
VOICE_AGENT_OLLAMA_URL = os.getenv("VOICE_AGENT_OLLAMA_URL", "http://127.0.0.1:11434").strip()
VOICE_AGENT_OLLAMA_MODEL = os.getenv("VOICE_AGENT_OLLAMA_MODEL", "qwen2.5:14b").strip()
# Chat mode sends ~25 tools plus long histories; 8k silently truncates the system prompt.
VOICE_AGENT_OLLAMA_NUM_CTX = int(os.getenv("VOICE_AGENT_OLLAMA_NUM_CTX", "16384"))
VOICE_AGENT_OLLAMA_KEEP_ALIVE = os.getenv("VOICE_AGENT_OLLAMA_KEEP_ALIVE", "60m").strip()
VOICE_AGENT_IDLE_TIMEOUT_SEC = int(os.getenv("VOICE_AGENT_IDLE_TIMEOUT_SEC", "45"))
# On-prem Whisper STT (ml_services /voice/transcribe); defaults to the first known ML node
VOICE_STT_URL = os.getenv("VOICE_STT_URL", "").strip()

# -----------------------------
# ML inference service (external ml_services/ on Server 2 — HTTP client only)
# -----------------------------
ML_SERVICE_URL = os.getenv("ML_SERVICE_URL", "").strip()
ML_SERVICE_PUBLIC_URL = os.getenv(
    "ML_SERVICE_PUBLIC_URL",
    os.getenv("ML_SERVICE_URL", ""),
).strip().rstrip("/")
ML_SERVICE_TIMEOUT = int(os.getenv("ML_SERVICE_TIMEOUT", "60"))
ML_VIDEO_SEARCH_TIMEOUT = int(os.getenv("ML_VIDEO_SEARCH_TIMEOUT", "3600"))
ML_VIDEO_SEARCH_MAX_BYTES = int(
    os.getenv("ML_VIDEO_SEARCH_MAX_BYTES", str(8 * 1024 * 1024 * 1024))
)  # 8GB — typical 1-hour CCTV export
# Find in Video over NVR recordings (ml/nvr_video_search.py). Recordings are pulled in pieces,
# searched and deleted one piece at a time.
FIND_IN_NVR_MAX_HOURS = float(os.getenv("FIND_IN_NVR_MAX_HOURS", "24"))
FIND_IN_NVR_MAX_CAMERAS = int(os.getenv("FIND_IN_NVR_MAX_CAMERAS", "16"))
FIND_IN_NVR_MAX_CAMERA_HOURS = float(os.getenv("FIND_IN_NVR_MAX_CAMERA_HOURS", "24"))
FIND_IN_NVR_PIECE_MINUTES = float(os.getenv("FIND_IN_NVR_PIECE_MINUTES", "15"))
FIND_IN_NVR_MIN_FREE_GB = float(os.getenv("FIND_IN_NVR_MIN_FREE_GB", "5"))
FIND_IN_NVR_MAX_MATCHES = int(os.getenv("FIND_IN_NVR_MAX_MATCHES", "200"))
ML_VIDEO_ANALYZE_MAX_BYTES = int(
    os.getenv("ML_VIDEO_ANALYZE_MAX_BYTES", str(1 * 1024 * 1024 * 1024))
)  # 1GB — Video AI Test uploads
FRONTEND_ORIGIN = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173").rstrip("/")

# -----------------------------
# go2rtc — All Cities viewing path (RTSP → WebRTC, separate from ML MJPEG)
# -----------------------------
GO2RTC_URL = os.getenv("GO2RTC_URL", "").strip().rstrip("/")
# h264 = ffmpeg transcode for Chrome/Edge WebRTC; copy = try native HEVC (limited browser support)
GO2RTC_VIDEO_MODE = os.getenv("GO2RTC_VIDEO_MODE", "h264").strip().lower()
GO2RTC_ENABLED = bool(GO2RTC_URL) and os.getenv("GO2RTC_ENABLED", "true").strip().lower() in (
    "true",
    "1",
    "yes",
)
# Wall main-stream pass-through: go2rtc re-muxes NVR H.265 to fMP4, browser decodes it (MSE).
# GO2RTC_TICKET_SECRET must equal the same key in frontend/.env (the /go2rtc relay checks it).
GO2RTC_MSE_ENABLED = os.getenv("GO2RTC_MSE_ENABLED", "true").strip().lower() in ("true", "1", "yes")
GO2RTC_TICKET_SECRET = os.getenv("GO2RTC_TICKET_SECRET", "").strip()
try:
    GO2RTC_TICKET_TTL_SEC = max(10, int(os.getenv("GO2RTC_TICKET_TTL_SEC", "60")))
except (TypeError, ValueError):
    GO2RTC_TICKET_TTL_SEC = 60
# All Cities viewing path (direct NVR via ffmpeg) — 0 = native 4K (grid + fullscreen)
try:
    VIEW_STREAM_MAX_WIDTH = max(0, int(os.getenv("VIEW_STREAM_MAX_WIDTH", "0")))
except (TypeError, ValueError):
    VIEW_STREAM_MAX_WIDTH = 0
try:
    VIEW_STREAM_FPS = max(5, min(int(os.getenv("VIEW_STREAM_FPS", "15")), 30))
except (TypeError, ValueError):
    VIEW_STREAM_FPS = 15
try:
    VIEW_STREAM_JPEG_QUALITY = max(2, min(int(os.getenv("VIEW_STREAM_JPEG_QUALITY", "3")), 12))
except (TypeError, ValueError):
    VIEW_STREAM_JPEG_QUALITY = 3
# Live-stream caps (ops_central.stream_limits). The All Cities wall opens one stream per
# tile (up to 64 on an 8x8 page) and only one user may watch it at a time (wall_lock.py),
# so the old 6-per-user cap made every tile after the 6th fail with 429.
try:
    OPS_MAX_STREAMS_PER_USER = max(0, int(os.getenv("OPS_MAX_STREAMS_PER_USER", "64")))
except (TypeError, ValueError):
    OPS_MAX_STREAMS_PER_USER = 64
try:
    OPS_MAX_CONCURRENT_STREAMS = max(0, int(os.getenv("OPS_MAX_CONCURRENT_STREAMS", "100")))
except (TypeError, ValueError):
    OPS_MAX_CONCURRENT_STREAMS = 100

# Video recovery — GPU acceleration (PyTorch CUDA + FFmpeg NVENC)
VIDEO_RECOVERY_USE_GPU = os.getenv("VIDEO_RECOVERY_USE_GPU", "True").lower() in ("true", "1", "yes")
VIDEO_RECOVERY_GPU_BATCH_SIZE = int(os.getenv("VIDEO_RECOVERY_GPU_BATCH_SIZE", "32"))

# Background detection worker (saves ML readings without browser open)
DETECTION_WORKER_ENABLED = os.getenv("DETECTION_WORKER_ENABLED", "True").lower() in ("true", "1", "yes")
DETECTION_WORKER_AUTO_START = os.getenv("DETECTION_WORKER_AUTO_START", "True").lower() in ("true", "1", "yes")
DETECTION_WORKER_INTERVAL_SEC = float(os.getenv("DETECTION_WORKER_INTERVAL_SEC", "2"))
DETECTION_WORKER_CAMERA_REFRESH_SEC = int(os.getenv("DETECTION_WORKER_CAMERA_REFRESH_SEC", "60"))
DETECTION_CLIP_REQUEUE_LIMIT = int(os.getenv("DETECTION_CLIP_REQUEUE_LIMIT", "50"))
DETECTION_CLIP_MAX_WORKERS = int(os.getenv("DETECTION_CLIP_MAX_WORKERS", "1"))
DETECTION_CLIP_MAX_QUEUE = int(os.getenv("DETECTION_CLIP_MAX_QUEUE", "50"))

# Camera Health / AI Suggestions — OpenCV metrics on sampled frames
CAMERA_HEALTH_WORKER_ENABLED = os.getenv("CAMERA_HEALTH_WORKER_ENABLED", "True").lower() in (
    "true",
    "1",
    "yes",
)
CAMERA_HEALTH_INTERVAL_SEC = float(os.getenv("CAMERA_HEALTH_INTERVAL_SEC", "45"))

# Infrastructure Monitoring — auto-sync cameras/NVRs + poll device status
INFRA_MONITORING_WORKER_ENABLED = os.getenv(
    "INFRA_MONITORING_WORKER_ENABLED", "True"
).lower() in ("true", "1", "yes")
INFRA_POLL_INTERVAL_SEC = float(os.getenv("INFRA_POLL_INTERVAL_SEC", "45"))

# Background worker throttling (cycle sleep + ffmpeg spawn spacing)
WORKER_MIN_CYCLE_SLEEP_MS = int(os.getenv("WORKER_MIN_CYCLE_SLEEP_MS", "100"))
FFMPEG_SNAPSHOT_MIN_INTERVAL_SEC = float(os.getenv("FFMPEG_SNAPSHOT_MIN_INTERVAL_SEC", "2"))
FFMPEG_SNAPSHOT_TIMEOUT_SEC = int(os.getenv("FFMPEG_SNAPSHOT_TIMEOUT_SEC", "12"))
FFMPEG_STIMEOUT_US = os.getenv("FFMPEG_STIMEOUT_US", "10000000")
FFMPEG_THREADS = os.getenv("FFMPEG_THREADS", "1")

# JPEG snapshot saved with each new detection event (DETECTION_CLIP_SECONDS is unused; kept for .env compat)
DETECTION_CLIP_ENABLED = os.getenv("DETECTION_CLIP_ENABLED", "true").strip().lower() in ("true", "1", "yes")
DETECTION_CLIP_SECONDS = int(os.getenv("DETECTION_CLIP_SECONDS", "7"))
# JPEG quality for new detection snapshots (75 ≈ 30% smaller than 88 with no visible loss)
DETECTION_SNAPSHOT_JPEG_QUALITY = int(os.getenv("DETECTION_SNAPSHOT_JPEG_QUALITY", "75"))
# Min seconds before the same label/class on one camera is saved again (0 = save every poll)
DETECTION_DEDUP_SECONDS = int(os.getenv("DETECTION_DEDUP_SECONDS", "5"))
# Object visits (one snapshot per visit). Exit = missing in N polls of its own camera AND gone ≥ min seconds,
# so slow round-robin polling cannot close a visit for an object that never moved.
OBJECT_EXIT_MISSED_POLLS = int(os.getenv("OBJECT_EXIT_MISSED_POLLS", "3"))
OBJECT_EXIT_MIN_SECONDS = int(os.getenv("OBJECT_EXIT_MIN_SECONDS", "60"))
# Enter = seen in N polls, or ML says the object has existed ≥ seconds (filters one-frame flickers)
OBJECT_ENTER_CONFIRM_POLLS = int(os.getenv("OBJECT_ENTER_CONFIRM_POLLS", "2"))
OBJECT_ENTER_CONFIRM_SECONDS = float(os.getenv("OBJECT_ENTER_CONFIRM_SECONDS", "1.0"))
# Stationary memory: same camera + same class group + box overlap ≥ IoU within window → same object
OBJECT_STATIONARY_IOU = float(os.getenv("OBJECT_STATIONARY_IOU", "0.6"))
# Or: most of the smaller box inside the other (seated person leaning / partly hidden) and sizes close
OBJECT_STATIONARY_CONTAIN = float(os.getenv("OBJECT_STATIONARY_CONTAIN", "0.8"))
OBJECT_STATIONARY_MAX_SCALE = float(os.getenv("OBJECT_STATIONARY_MAX_SCALE", "1.6"))
OBJECT_STATIONARY_WINDOW_MIN = int(os.getenv("OBJECT_STATIONARY_WINDOW_MIN", "10"))
# Below this appearance similarity a box in the same spot is a different object (e.g. another car parked there)
OBJECT_STATIONARY_MIN_REID = float(os.getenv("OBJECT_STATIONARY_MIN_REID", "0.75"))
# Safety net for cameras that stopped reporting: close visits not refreshed for this long
OBJECT_STALE_VISIT_MINUTES = int(os.getenv("OBJECT_STALE_VISIT_MINUTES", "10"))
# Motion clips: ML nodes record 10-30 s video when objects move; background workers collect them
MOTION_CLIP_PULL_ENABLED = os.getenv("MOTION_CLIP_PULL_ENABLED", "True").lower() in ("true", "1", "yes")
MOTION_CLIP_PULL_INTERVAL_SEC = float(os.getenv("MOTION_CLIP_PULL_INTERVAL_SEC", "10"))
# Clips older than this are deleted (0 = keep forever); legacy "danger" clips (old weapon / fire alerts) kept longer
MOTION_CLIP_RETENTION_DAYS = int(os.getenv("MOTION_CLIP_RETENTION_DAYS", "7"))
MOTION_CLIP_DANGER_RETENTION_DAYS = int(os.getenv("MOTION_CLIP_DANGER_RETENTION_DAYS", "90"))
# All clips together stay under this size; oldest normal clips go first (0 = no cap)
MOTION_CLIP_MAX_GB = float(os.getenv("MOTION_CLIP_MAX_GB", "200"))
# Crowd: person_count > threshold → one DetectionEvent + realtime alert; clears when ≤ threshold
CROWD_ALERT_ENABLED = os.getenv("CROWD_ALERT_ENABLED", "true").strip().lower() in ("true", "1", "yes")
CROWD_ALERT_THRESHOLD = int(os.getenv("CROWD_ALERT_THRESHOLD", "10"))
CROWD_ALERT_MIN_CONFIDENCE = float(os.getenv("CROWD_ALERT_MIN_CONFIDENCE", "0.25"))
# Same episode technique for phone alerts (mobile phone detected on phone_detection cameras:
# save once + notify once per episode)
ALERT_EPISODE_ENABLED = os.getenv("ALERT_EPISODE_ENABLED", "true").strip().lower() in ("true", "1", "yes")
ALERT_EPISODE_MIN_CONFIDENCE = float(os.getenv("ALERT_EPISODE_MIN_CONFIDENCE", "0.25"))
# Phone alerts need at least this confidence. The ML detector keeps boxes from 0.20, but on these
# cameras its 0.20-0.30 boxes were mostly other objects (a fire extinguisher, things on desks).
PHONE_ALERT_MIN_CONFIDENCE = float(os.getenv("PHONE_ALERT_MIN_CONFIDENCE", "0.30"))
# A phone alert needs a person holding it or right next to it: a phone-like object in an empty room
# is never alerted. The person box is grown by this share of its size before the check.
PHONE_ALERT_REQUIRE_PERSON = os.getenv("PHONE_ALERT_REQUIRE_PERSON", "true").strip().lower() in ("1", "true", "yes")
PHONE_ALERT_PERSON_MARGIN = float(os.getenv("PHONE_ALERT_PERSON_MARGIN", "0.25"))
# Every phone camera is looked at this often (seconds), apart from the slower detection worker.
PHONE_WATCH_ENABLED = os.getenv("PHONE_WATCH_ENABLED", "true").strip().lower() in ("1", "true", "yes")
PHONE_WATCH_INTERVAL_SEC = float(os.getenv("PHONE_WATCH_INTERVAL_SEC", "1"))
# The phone must be out of view this long before the same camera alerts again (detections flicker).
PHONE_ALERT_REARM_SEC = float(os.getenv("PHONE_ALERT_REARM_SEC", "60"))
# A phone alert at the same spot on a camera is raised once per this many hours (0 = off)
ALERT_SAME_SPOT_HOURS = float(os.getenv("ALERT_SAME_SPOT_HOURS", "12"))

# Attendance — decision engine. Faces are recognised by the ML node's GPU face engine
# (ml_services/face_engine.py, InsightFace buffalo_l); the backend has no face model.
ATTENDANCE_CAMERA_MARK_COOLDOWN_SECONDS = int(os.getenv("ATTENDANCE_CAMERA_MARK_COOLDOWN_SECONDS", "120"))
ATTENDANCE_MIN_CHECKOUT_HOURS = float(os.getenv("ATTENDANCE_MIN_CHECKOUT_HOURS", "4"))
# Exit-camera check-out after fewer hours than this marks a half day. Blank = half the
# employee's shift (or 4 h when no shift is set).
ATTENDANCE_HALF_DAY_HOURS = os.getenv("ATTENDANCE_HALF_DAY_HOURS", "").strip() or None
ATTENDANCE_MIN_CHECKOUT_AFTER_IN_MINUTES = float(
    os.getenv("ATTENDANCE_MIN_CHECKOUT_AFTER_IN_MINUTES", "1")
)
ATTENDANCE_WORK_START = os.getenv("ATTENDANCE_WORK_START", "09:00")
ATTENDANCE_LATE_AFTER = os.getenv("ATTENDANCE_LATE_AFTER", "09:30")
ATTENDANCE_MIN_ENROLLMENT_IMAGES = int(os.getenv("ATTENDANCE_MIN_ENROLLMENT_IMAGES", "5"))
ATTENDANCE_WEBCAM_SIMILARITY_THRESHOLD = float(
    os.getenv("ATTENDANCE_WEBCAM_SIMILARITY_THRESHOLD", "0.45")
)
ATTENDANCE_CCTV_SIMILARITY_THRESHOLD = float(
    os.getenv("ATTENDANCE_CCTV_SIMILARITY_THRESHOLD", "0.50")
)
# Start the CCTV attendance workers at boot (gunicorn/uvicorn). They poll the ML node's live face
# tracks of `attendance` cameras — no extra stream or model; off = start them from Attendance Monitor.
ATTENDANCE_CCTV_AUTOSTART = os.getenv("ATTENDANCE_CCTV_AUTOSTART", "False").lower() in (
    "true",
    "1",
    "yes",
)
# Tag of the ML node's face model (must equal its ML_FACE_MODEL); CCTV samples are stored with it.
ATTENDANCE_INSIGHTFACE_MODEL = os.getenv("ATTENDANCE_INSIGHTFACE_MODEL", "buffalo_l")
# Seconds between polls of a camera's live face tracks.
ATTENDANCE_CCTV_SCAN_INTERVAL = float(os.getenv("ATTENDANCE_CCTV_SCAN_INTERVAL", "0.5"))
# Visitor Identity gallery — separate from staff attendance. Never punches attendance.
VISITOR_MIN_ENROLLMENT_IMAGES = int(os.getenv("VISITOR_MIN_ENROLLMENT_IMAGES", "3"))
VISITOR_MAX_ENROLLMENT_IMAGES = int(os.getenv("VISITOR_MAX_ENROLLMENT_IMAGES", "5"))
VISITOR_FACE_SIMILARITY_THRESHOLD = float(os.getenv("VISITOR_FACE_SIMILARITY_THRESHOLD", "0.42"))
VISITOR_GALLERY_CACHE_SECONDS = int(os.getenv("VISITOR_GALLERY_CACHE_SECONDS", "30"))

ATTENDANCE_MARK_ON_FACE_RECOGNITION_CAMERAS = os.getenv(
    "ATTENDANCE_MARK_ON_FACE_RECOGNITION_CAMERAS", "True"
).lower() in ("true", "1", "yes")
ATTENDANCE_MARK_ON_ALL_CAMERAS = os.getenv("ATTENDANCE_MARK_ON_ALL_CAMERAS", "False").lower() in (
    "true",
    "1",
    "yes",
)
ATTENDANCE_SNAPSHOT_ENABLED = os.getenv("ATTENDANCE_SNAPSHOT_ENABLED", "True").lower() in (
    "true",
    "1",
    "yes",
)
ATTENDANCE_VIDEO_SECONDS = float(os.getenv("ATTENDANCE_VIDEO_SECONDS", "5"))
ATTENDANCE_VIDEO_FPS = int(os.getenv("ATTENDANCE_VIDEO_FPS", "10"))
ATTENDANCE_VIDEO_WIDTH = int(os.getenv("ATTENDANCE_VIDEO_WIDTH", "1280"))
ATTENDANCE_VIDEO_JPEG_QUALITY = int(os.getenv("ATTENDANCE_VIDEO_JPEG_QUALITY", "90"))
ATTENDANCE_VIDEO_CRF = int(os.getenv("ATTENDANCE_VIDEO_CRF", "18"))

# Person Journey — cross-camera tracking (parallel to detection worker; does not replace it)
PERSON_JOURNEY_WORKER_ENABLED = os.getenv("PERSON_JOURNEY_WORKER_ENABLED", "False").lower() in (
    "true",
    "1",
    "yes",
)
PERSON_JOURNEY_SYNC_INTERVAL_SEC = int(os.getenv("PERSON_JOURNEY_SYNC_INTERVAL_SEC", "60"))
PERSON_JOURNEY_BACKEND_URL = os.getenv("PERSON_JOURNEY_BACKEND_URL", "http://127.0.0.1:8000").strip()
_ingest_token = os.getenv("PERSON_JOURNEY_INGEST_TOKEN", "").strip()
if not _ingest_token:
    import hashlib

    _ingest_token = hashlib.sha256(f"tekeye-journey-ingest:{SECRET_KEY}".encode()).hexdigest()
PERSON_JOURNEY_INGEST_TOKEN = _ingest_token
PERSON_JOURNEY_LIVE_INGEST_ENABLED = os.getenv("PERSON_JOURNEY_LIVE_INGEST_ENABLED", "True").lower() in (
    "true",
    "1",
    "yes",
)
PERSON_JOURNEY_LIVE_INGEST_INTERVAL_SEC = float(os.getenv("PERSON_JOURNEY_LIVE_INGEST_INTERVAL_SEC", "2"))
PERSON_JOURNEY_LIVE_CAMERA_REFRESH_SEC = int(os.getenv("PERSON_JOURNEY_LIVE_CAMERA_REFRESH_SEC", "60"))
# When journey ML pipelines are ingesting, live ingest skips unknowns (pipeline uses track+ReID).
# Leave empty for auto-detect; set True/False to force.
PERSON_JOURNEY_LIVE_INGEST_UNKNOWN_ENABLED = os.getenv("PERSON_JOURNEY_LIVE_INGEST_UNKNOWN_ENABLED", "")
# When False (default), one timeline record per camera visit — extended while the person stays.
# When True, every sighting is stored as its own row (noisy).
JOURNEY_KEEP_ALL_EVENTS = os.getenv("JOURNEY_KEEP_ALL_EVENTS", "False").lower() in ("true", "1", "yes")
# A person's stay on one camera is ONE timeline record; out of view longer than this (or seen on another
# camera meanwhile) starts a new visit record with its own snapshot.
JOURNEY_VISIT_GAP_SECONDS = float(os.getenv("JOURNEY_VISIT_GAP_SECONDS", "120"))
PERSON_JOURNEY_INGEST_DEDUP_SECONDS = float(os.getenv("PERSON_JOURNEY_INGEST_DEDUP_SECONDS", "3"))
# ArcFace (InsightFace buffalo_l) cosine; 0.72 was the old SFace value. Calibrate on real cameras.
JOURNEY_FACE_MATCH_THRESHOLD = float(os.getenv("JOURNEY_FACE_MATCH_THRESHOLD", "0.50"))
# OSNet features are non-negative: different people typically score 0.55–0.70 cosine on these cameras
# (measured: 65% of different-people pairs pass 0.55). Track-averaged same-person scores are ~0.85+.
JOURNEY_REID_MATCH_THRESHOLD = float(os.getenv("JOURNEY_REID_MATCH_THRESHOLD", "0.80"))
# Stricter bar when the person was last seen longer ago than JOURNEY_RECENT_WINDOW_SECONDS.
JOURNEY_REID_LONG_GAP_THRESHOLD = float(os.getenv("JOURNEY_REID_LONG_GAP_THRESHOLD", "0.85"))
# Best candidate must beat the runner-up by this much, otherwise the identity is ambiguous (new ID).
JOURNEY_REID_MARGIN = float(os.getenv("JOURNEY_REID_MARGIN", "0.04"))
# How long clothing-based (ReID) re-identification remembers a person; faces are remembered longer.
JOURNEY_REID_MEMORY_HOURS = float(os.getenv("JOURNEY_REID_MEMORY_HOURS", "12"))
JOURNEY_FACE_MEMORY_DAYS = float(os.getenv("JOURNEY_FACE_MEMORY_DAYS", "30"))
# A person with another live track on the same camera within this many seconds cannot be the new track.
JOURNEY_SIMULTANEOUS_SECONDS = float(os.getenv("JOURNEY_SIMULTANEOUS_SECONDS", "4"))
# Every minute, recent IDs whose averaged appearance is at least this similar — and that were never on the
# same camera at the same time — are merged (heals one person split into several IDs).
JOURNEY_CONSOLIDATE_THRESHOLD = float(os.getenv("JOURNEY_CONSOLIDATE_THRESHOLD", "0.82"))
# Two IDs seen on DIFFERENT cameras at the same time for longer than this are different people (0 = off,
# e.g. when two cameras watch the same area).
JOURNEY_CROSS_CAMERA_OVERLAP_SECONDS = float(os.getenv("JOURNEY_CROSS_CAMERA_OVERLAP_SECONDS", "30"))
# An "active" local track not updated for this long is finished; its ByteTrack id may be reused by someone else.
JOURNEY_TRACK_STALE_SECONDS = float(os.getenv("JOURNEY_TRACK_STALE_SECONDS", "60"))
# Legacy (no longer used for decisions; kept so old .env files still load).
JOURNEY_REID_CROSS_CAMERA_THRESHOLD = float(os.getenv("JOURNEY_REID_CROSS_CAMERA_THRESHOLD", "0.80"))
JOURNEY_COMBINED_MATCH_THRESHOLD = float(os.getenv("JOURNEY_COMBINED_MATCH_THRESHOLD", "0.70"))
JOURNEY_MAX_TRAVEL_SECONDS = int(os.getenv("JOURNEY_MAX_TRAVEL_SECONDS", "300"))
JOURNEY_RECENT_WINDOW_SECONDS = int(os.getenv("JOURNEY_RECENT_WINDOW_SECONDS", "900"))
# Unknown journeys require person-like bbox + (face/ReID or this confidence).
JOURNEY_UNKNOWN_MIN_CONFIDENCE = float(os.getenv("JOURNEY_UNKNOWN_MIN_CONFIDENCE", "0.88"))
# 3840 = 4K width cap; 0 = native camera resolution (no ffmpeg scale).
# Shared-session default: prefer ML Camera Session frames (JOURNEY_SNAPSHOT_NATIVE=False).
JOURNEY_SNAPSHOT_WIDTH = int(os.getenv("JOURNEY_SNAPSHOT_WIDTH", "1920"))
JOURNEY_SNAPSHOT_JPEG_QUALITY = int(os.getenv("JOURNEY_SNAPSHOT_JPEG_QUALITY", "98"))
# Person Journey UI always shows the cropped person. When True, also store the
# annotated full camera frame on the event (metadata.full_snapshot_path).
JOURNEY_SNAPSHOT_FULL_FRAME = os.getenv("JOURNEY_SNAPSHOT_FULL_FRAME", "True").lower() in (
    "true",
    "1",
    "yes",
)
JOURNEY_SNAPSHOT_NATIVE = os.getenv("JOURNEY_SNAPSHOT_NATIVE", "False").lower() in (
    "true",
    "1",
    "yes",
)
JOURNEY_SNAPSHOT_CROP_MIN_SIDE = int(os.getenv("JOURNEY_SNAPSHOT_CROP_MIN_SIDE", "720"))
JOURNEY_SNAPSHOT_CROP_MAX_SIDE = int(os.getenv("JOURNEY_SNAPSHOT_CROP_MAX_SIDE", "1600"))
JOURNEY_SNAPSHOT_MAX_WORKERS = int(os.getenv("JOURNEY_SNAPSHOT_MAX_WORKERS", "1"))
JOURNEY_SNAPSHOT_MAX_QUEUE = int(os.getenv("JOURNEY_SNAPSHOT_MAX_QUEUE", "40"))
JOURNEY_SNAPSHOT_TASK_TIMEOUT_SEC = float(os.getenv("JOURNEY_SNAPSHOT_TASK_TIMEOUT_SEC", "30"))
# When False, detection/journey/attendance snapshots never open a second FFmpeg RTSP.
CLIP_ALLOW_DIRECT_RTSP = os.getenv("CLIP_ALLOW_DIRECT_RTSP", "False").lower() in (
    "true",
    "1",
    "yes",
)

# CCTV stream FPS for ffmpeg proxy (RTSP URLs are built dynamically from NVR DB records)
CAMERA_STREAM_FPS = int(os.getenv("ML_LIVE_STREAM_FPS", "25"))
# 0 = native 4K from NVR main stream in Django camera preview MJPEG
CAMERA_PREVIEW_MAX_WIDTH = int(os.getenv("CAMERA_PREVIEW_MAX_WIDTH", "0"))
# Never fall back to NVR substream for attendance/CCTV OpenCV readers
RTSP_MAIN_STREAM_ONLY = os.getenv("RTSP_MAIN_STREAM_ONLY", "True").lower() in ("true", "1", "yes")

# GPU load guard (ops_central/gpu_guard.py): removes un-pinned cameras from an overloaded ML
# server before it crashes and alerts admins. Runs in `manage.py run_background_workers`.
GPU_GUARD_ENABLED = os.getenv("GPU_GUARD_ENABLED", "True").lower() in ("true", "1", "yes")
GPU_GUARD_CHECK_SEC = float(os.getenv("GPU_GUARD_CHECK_SEC", "20"))
GPU_GUARD_STRIKES = int(os.getenv("GPU_GUARD_STRIKES", "3"))  # overloaded checks in a row before acting
GPU_GUARD_COOLDOWN_SEC = float(os.getenv("GPU_GUARD_COOLDOWN_SEC", "120"))  # wait after removing cameras
GPU_GUARD_MEM_PCT = float(os.getenv("GPU_GUARD_MEM_PCT", "92"))  # GPU memory used %
GPU_GUARD_HOST_RAM_PCT = float(os.getenv("GPU_GUARD_HOST_RAM_PCT", "92"))  # ML server RAM used %
GPU_GUARD_UTIL_PCT = float(os.getenv("GPU_GUARD_UTIL_PCT", "97"))  # GPU busy % (only with starving cameras)
GPU_GUARD_STARVED_RATIO = float(os.getenv("GPU_GUARD_STARVED_RATIO", "0.2"))
GPU_GUARD_SHED_FRACTION = float(os.getenv("GPU_GUARD_SHED_FRACTION", "0.10"))  # cameras removed per step
GPU_GUARD_MAX_SHED_FRACTION = float(os.getenv("GPU_GUARD_MAX_SHED_FRACTION", "0.5"))  # max per incident
GPU_GUARD_HEALTHY_RESET_SEC = float(os.getenv("GPU_GUARD_HEALTHY_RESET_SEC", "300"))
# Load balancing between GPUs (ops_central.gpu_balancer): move cameras instead of stopping them
GPU_BALANCE_ENABLED = os.getenv("GPU_BALANCE_ENABLED", "True").lower() in ("true", "1", "yes")
GPU_FAILOVER_AFTER_SEC = float(os.getenv("GPU_FAILOVER_AFTER_SEC", "90"))  # silent this long -> move its cameras
GPU_BALANCE_MAX_MOVES = int(os.getenv("GPU_BALANCE_MAX_MOVES", "2"))  # cameras moved per round
GPU_BALANCE_COOLDOWN_SEC = float(os.getenv("GPU_BALANCE_COOLDOWN_SEC", "60"))  # wait between balancing rounds
GPU_BALANCE_DEFAULT_CAPACITY = int(os.getenv("GPU_BALANCE_DEFAULT_CAPACITY", "25"))  # weight when no camera limit
# Wall tiles (?quality=sub): NVR sub-stream, CPU decode unless this is true
VIEW_SUB_STREAM_GPU = os.getenv("VIEW_SUB_STREAM_GPU", "False").lower() in ("true", "1", "yes")
VIEW_SUB_FALLBACK_WIDTH = int(os.getenv("VIEW_SUB_FALLBACK_WIDTH", "960"))  # NVRs without a known sub-stream

# CIIS PWA mobile device / session enforcement
CIIS_HEARTBEAT_INTERVAL = int(os.getenv("CIIS_HEARTBEAT_INTERVAL", "60"))
CIIS_DEVICE_STALE_AFTER = int(os.getenv("CIIS_DEVICE_STALE_AFTER", "180"))
CIIS_DEVICE_OFFLINE_ALERT_AFTER = int(os.getenv("CIIS_DEVICE_OFFLINE_ALERT_AFTER", "300"))
CIIS_DEVICE_OFFLINE_EXTENDED_AFTER = int(os.getenv("CIIS_DEVICE_OFFLINE_EXTENDED_AFTER", "600"))
CIIS_GPS_OFFLINE_AFTER = int(os.getenv("CIIS_GPS_OFFLINE_AFTER", "300"))
CIIS_MONITOR_INTERVAL = int(os.getenv("CIIS_MONITOR_INTERVAL", "60"))
CIIS_MAX_ACTIVE_MOBILE_DEVICES = int(os.getenv("CIIS_MAX_ACTIVE_MOBILE_DEVICES", "1"))
# ALLOW_WITH_ALERT | BLOCK | REVOKE_OLD
CIIS_MULTI_DEVICE_POLICY = os.getenv("CIIS_MULTI_DEVICE_POLICY", "ALLOW_WITH_ALERT").strip().upper()

# -----------------------------
# City ↔ HQ sync (city_sync)
# One codebase for every site; the role comes only from .env.
# SYSTEM_ROLE / LOCATION_CODE / NODE_ID have no defaults on purpose: a server
# with a missing .env must refuse to start rather than act as the wrong site.
# -----------------------------
SYSTEM_ROLE = os.getenv("SYSTEM_ROLE", "").strip().lower()
LOCATION_CODE = os.getenv("LOCATION_CODE", "").strip().upper()
NODE_ID = os.getenv("NODE_ID", "").strip()
APP_VERSION = os.getenv("APP_VERSION", "1.0.0").strip()
SYNC_SCHEMA_VERSION = int(os.getenv("SYNC_SCHEMA_VERSION", "1"))
ALLOWED_LOCATION_CODES = _env_list(
    "ALLOWED_LOCATION_CODES",
    # Islamabad is the only site in this deployment.
    "ISLAMABAD",
)
HQ_SYNC_URL = os.getenv("HQ_SYNC_URL", "").strip().rstrip("/")
# HQ only: address cities use to reach this server (shown in the Locations page .env snippet).
HQ_PUBLIC_URL = os.getenv("HQ_PUBLIC_URL", "").strip().rstrip("/")
SYNC_API_KEY = os.getenv("SYNC_API_KEY", "").strip()
SYNC_API_KEY_FILE = os.getenv("SYNC_API_KEY_FILE", "").strip()
SYNC_API_KEYS = os.getenv("SYNC_API_KEYS", "").strip()
# Alpha AI Tracker pulls the employee list from /api/integration/alpha/employees/ with this key.
# Read-only, separate from the city-sync keys. Empty = the endpoint answers 404.
ALPHA_INTEGRATION_API_KEY = os.getenv("ALPHA_INTEGRATION_API_KEY", "").strip()
# After a staff save/delete, CIIS pings Alpha here so it syncs at once (users/alpha_notify.py).
# Empty = no ping; Alpha still pulls on its own timer.
ALPHA_SYNC_NOTIFY_URL = os.getenv("ALPHA_SYNC_NOTIFY_URL", "").strip()
ALPHA_NOTIFY_DEBOUNCE_SEC = float(os.getenv("ALPHA_NOTIFY_DEBOUNCE_SEC", "0.2") or 0.2)
# HQ: Ed25519 key that signs camera view passes. City: HQ's public key. Never in the DB.
VIEW_PASS_KEY_DIR = os.getenv("VIEW_PASS_KEY_DIR", str(BASE_DIR / ".keys")).strip()
# Key for encrypted DB columns (config/field_crypto.py). Empty = backend/.keys/field_encryption.key.
# One key per site. BACK IT UP: without it encrypted data cannot be read.
FIELD_ENCRYPTION_KEY = os.getenv("FIELD_ENCRYPTION_KEY", "").strip()
FIELD_ENCRYPTION_OLD_KEYS = os.getenv("FIELD_ENCRYPTION_OLD_KEYS", "").strip()
SYNC_OUTBOX_ENABLED = os.getenv("SYNC_OUTBOX_ENABLED", "True").lower() in ("true", "1", "yes")
# False: normal deletes work and are sent to HQ as tombstones. True: block deletes of synced rows.
SYNC_FORBID_HARD_DELETE = os.getenv("SYNC_FORBID_HARD_DELETE", "False").lower() in ("true", "1", "yes")
SYNC_REQUIRE_NTP = os.getenv("SYNC_REQUIRE_NTP", "False").lower() in ("true", "1", "yes")
SYNC_MAX_CLOCK_DRIFT_SECONDS = float(os.getenv("SYNC_MAX_CLOCK_DRIFT_SECONDS", "5"))
SYNC_SKIP_BOOT_CHECK = os.getenv("SYNC_SKIP_BOOT_CHECK", "False").lower() in ("true", "1", "yes")
SYNC_HQ_ACCEPTS_CITY_WRITES = os.getenv("SYNC_HQ_ACCEPTS_CITY_WRITES", "False").lower() in (
    "true",
    "1",
    "yes",
)
OUTBOX_POLL_INTERVAL = float(os.getenv("OUTBOX_POLL_INTERVAL", "2"))
OUTBOX_BATCH_SIZE = int(os.getenv("OUTBOX_BATCH_SIZE", "200"))
OUTBOX_MIN_AGE_SECONDS = float(os.getenv("OUTBOX_MIN_AGE_SECONDS", "2"))
OUTBOX_HTTP_TIMEOUT = float(os.getenv("OUTBOX_HTTP_TIMEOUT", "30"))
OUTBOX_MAX_ATTEMPTS_BEFORE_DEAD = int(os.getenv("OUTBOX_MAX_ATTEMPTS_BEFORE_DEAD", "20"))
SYNC_MAX_BATCH_SIZE_ACCEPTED = int(os.getenv("SYNC_MAX_BATCH_SIZE_ACCEPTED", "500"))
SYNC_HEARTBEAT_INTERVAL = float(os.getenv("SYNC_HEARTBEAT_INTERVAL", "30"))
SYNC_GRID_OFFLINE_AFTER_SEC = int(os.getenv("SYNC_GRID_OFFLINE_AFTER_SEC", "90"))
SYNC_BACKUP_STALE_HOURS = float(os.getenv("SYNC_BACKUP_STALE_HOURS", "26"))
SYNC_MEDIA_ENABLED = os.getenv("SYNC_MEDIA_ENABLED", "True").lower() in ("true", "1", "yes")
SYNC_MEDIA_POLL_INTERVAL = float(os.getenv("SYNC_MEDIA_POLL_INTERVAL", "5"))
SYNC_MEDIA_CHUNK_SIZE = int(os.getenv("SYNC_MEDIA_CHUNK_SIZE", str(4 * 1024 * 1024)))
SYNC_MEDIA_MAX_ATTEMPTS = int(os.getenv("SYNC_MEDIA_MAX_ATTEMPTS", "30"))
SYNC_HQ_MEDIA_ROOT = os.getenv("SYNC_HQ_MEDIA_ROOT", "").strip()
SYNC_REFERENCE_ENABLED = os.getenv("SYNC_REFERENCE_ENABLED", "True").lower() in ("true", "1", "yes")
SYNC_REFERENCE_POLL_INTERVAL = float(os.getenv("SYNC_REFERENCE_POLL_INTERVAL", "300"))
SYNC_RPO_DB_MINUTES = int(os.getenv("SYNC_RPO_DB_MINUTES", "15"))
SYNC_RPO_MEDIA_HOURS = int(os.getenv("SYNC_RPO_MEDIA_HOURS", "24"))
SYNC_RTO_SERVICE_HOURS = int(os.getenv("SYNC_RTO_SERVICE_HOURS", "8"))
SYNC_RTO_MEDIA_HOURS = int(os.getenv("SYNC_RTO_MEDIA_HOURS", "48"))

# Errors (with tracebacks) also go to a rotating file, so crashes such as "Login crashed"
# can be read after the fact, not only in the runserver window. Console output unchanged.
DJANGO_ERROR_LOG = Path(os.getenv("DJANGO_ERROR_LOG", str(BASE_DIR / "logs_runtime" / "django_errors.log")))
DJANGO_ERROR_LOG.parent.mkdir(parents=True, exist_ok=True)
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "detailed": {"format": "%(asctime)s %(levelname)s %(process)d %(name)s: %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
        "error_file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(DJANGO_ERROR_LOG),
            "maxBytes": 10 * 1024 * 1024,
            "backupCount": 5,
            "encoding": "utf-8",
            "delay": True,
            "level": "ERROR",
            "formatter": "detailed",
        },
    },
    "root": {"handlers": ["console", "error_file"], "level": "WARNING"},
}
