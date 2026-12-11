"""Safe ONNX Runtime defaults for every session in the ML process.

ONNX Runtime's default CPU thread pool has one thread per physical core, and those threads
spin while waiting for work. InsightFace, anti-spoof and Ultralytics' ONNX backend all create
sessions with default options, so one ML node ended up with ~28 threads per pool burning
cores. That starved the threads that launch GPU work: a 20 ms YOLO call took 3+ s and the
live cameras stalled.

install() swaps onnxruntime.InferenceSession for a subclass that, when the caller passes no
SessionOptions, uses a small non-spinning pool (ML_ORT_THREADS, default 2). The models still
run on the GPU (DirectML / CUDA); the CPU pool only handles the few ops left on the CPU.
Callers that pass their own SessionOptions are not changed.

DirectML (Windows dev PCs): every session that runs on DmlExecutionProvider shares ONE
process-wide lock around run(). Each model already serialised its own calls, but the face,
anti-spoof, pose and phone sessions could still run on the DirectML device at the same time;
under load (live cameras + enrollment photo checks) that crashed the whole ML process with an
access violation inside onnxruntime / the GPU driver. CUDA sessions (the servers) are not
affected. ML_DML_SERIALIZE=false turns the shared lock off.
"""

from __future__ import annotations

import os
import threading

_installed = False
# Shared by every DirectML session in this process (see module docstring).
DML_RUN_LOCK = threading.RLock()


def _serialize_dml() -> bool:
    return os.getenv("ML_DML_SERIALIZE", "true").strip().lower() in ("1", "true", "yes")


def _uses_dml(session) -> bool:
    try:
        return "DmlExecutionProvider" in (session.get_providers() or [])
    except Exception:
        return False


def _threads() -> int:
    try:
        return max(1, int(os.getenv("ML_ORT_THREADS", "2")))
    except ValueError:
        return 2


def session_options(providers=None):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = _threads()
    opts.inter_op_num_threads = 1
    opts.add_session_config_entry("session.intra_op.allow_spinning", "0")
    opts.add_session_config_entry("session.inter_op.allow_spinning", "0")
    names = [p[0] if isinstance(p, (tuple, list)) else p for p in (providers or [])]
    if "DmlExecutionProvider" in names:
        # DirectML needs these (it otherwise switches them off itself with a warning).
        opts.enable_mem_pattern = False
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    return opts


def make_tuned_session_class(base):
    """``base`` (onnxruntime.InferenceSession) with tuned default options and the DML run lock."""

    class TunedInferenceSession(base):  # type: ignore[misc, valid-type]
        def __init__(self, path_or_bytes, sess_options=None, providers=None, provider_options=None, **kwargs):
            if sess_options is None:
                sess_options = session_options(providers)
            super().__init__(path_or_bytes, sess_options, providers, provider_options, **kwargs)
            self._ciis_dml_lock = DML_RUN_LOCK if (_serialize_dml() and _uses_dml(self)) else None

        def run(self, *args, **kwargs):
            lock = getattr(self, "_ciis_dml_lock", None)
            if lock is None:
                return super().run(*args, **kwargs)
            with lock:
                return super().run(*args, **kwargs)

        def run_with_iobinding(self, *args, **kwargs):
            lock = getattr(self, "_ciis_dml_lock", None)
            if lock is None:
                return super().run_with_iobinding(*args, **kwargs)
            with lock:
                return super().run_with_iobinding(*args, **kwargs)

    TunedInferenceSession.__name__ = "InferenceSession"
    TunedInferenceSession.__qualname__ = "InferenceSession"
    return TunedInferenceSession


def install() -> None:
    """Patch onnxruntime.InferenceSession once (no-op when onnxruntime is missing or disabled)."""
    global _installed
    if _installed or os.getenv("ML_ORT_TUNING", "true").strip().lower() not in ("1", "true", "yes"):
        return
    try:
        import onnxruntime as ort
    except Exception:
        return
    TunedInferenceSession = make_tuned_session_class(ort.InferenceSession)
    ort.InferenceSession = TunedInferenceSession
    try:
        import onnxruntime.capi.onnxruntime_inference_collection as coll

        coll.InferenceSession = TunedInferenceSession
    except Exception:
        pass
    _installed = True
