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
"""

from __future__ import annotations

import os

_installed = False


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


def install() -> None:
    """Patch onnxruntime.InferenceSession once (no-op when onnxruntime is missing or disabled)."""
    global _installed
    if _installed or os.getenv("ML_ORT_TUNING", "true").strip().lower() not in ("1", "true", "yes"):
        return
    try:
        import onnxruntime as ort
    except Exception:
        return
    base = ort.InferenceSession

    class TunedInferenceSession(base):  # type: ignore[misc, valid-type]
        def __init__(self, path_or_bytes, sess_options=None, providers=None, provider_options=None, **kwargs):
            if sess_options is None:
                sess_options = session_options(providers)
            super().__init__(path_or_bytes, sess_options, providers, provider_options, **kwargs)

    TunedInferenceSession.__name__ = "InferenceSession"
    TunedInferenceSession.__qualname__ = "InferenceSession"
    ort.InferenceSession = TunedInferenceSession
    try:
        import onnxruntime.capi.onnxruntime_inference_collection as coll

        coll.InferenceSession = TunedInferenceSession
    except Exception:
        pass
    _installed = True
