"""Self-check for the standalone v1.0 ONNX Python package on a target machine."""

from __future__ import annotations

import importlib
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent


def main() -> None:
    required_pkgs = ("torch", "ultralytics", "onnx", "onnxruntime", "cv2", "scipy", "yaml", "numpy")
    for name in required_pkgs:
        mod = importlib.import_module(name)
        ver = getattr(mod, "__version__", "ok")
        print(f"[OK] {name}: {ver}")

    import onnxruntime as ort
    import torch
    from ultralytics import YOLO
    import cctv_core  # noqa: F401

    print("[OK] cctv_core module imported cleanly.")
    print(f"[OK] ONNX Runtime Providers: {ort.get_available_providers()}")
    if torch.cuda.is_available():
        free_b, total_b = torch.cuda.mem_get_info()
        print(f"[OK] CUDA GPU: {torch.cuda.get_device_name(0)} ({free_b / 1024**2:.0f}/{total_b / 1024**2:.0f} MiB free)")
    else:
        print("[WARN] CUDA GPU not detected — will run on CPU.")

    required_files = [
        "cctv_core.py",
        "run_live.py",
        "configs/local_dev.yaml",
        "configs/l4_server_50cam.yaml",
        "models/onnx/yolo26x.onnx",
        "models/onnx/yolo26x-pose.onnx",
        "models/onnx/osnet_x1_0_msmt17.onnx",
        "data/sample_videos/synthetic_cctv_lot.mp4",
        "data/sample_videos/synthetic_cctv_lot_gt.json",
    ]
    for rel in required_files:
        p = ROOT / rel
        assert p.is_file(), f"Missing packaged file: {p}"
        print(f"[OK] {rel} ({p.stat().st_size / 1024**2:.2f} MB)")

    osnet_sess = ort.InferenceSession(str(ROOT / "models/onnx/osnet_x1_0_msmt17.onnx"), providers=["CPUExecutionProvider"])
    in_name = osnet_sess.get_inputs()[0].name
    emb = osnet_sess.run(None, {in_name: np.zeros((2, 3, 256, 128), dtype=np.float32)})[0]
    assert emb.shape == (2, 512), f"Unexpected OSNet ONNX shape: {emb.shape}"
    print(f"[OK] OSNet-x1.0 ONNX inference smoke test passed: output={emb.shape}")

    dummy = np.zeros((480, 640, 3), dtype=np.uint8)
    det_m = YOLO(str(ROOT / "models/onnx/yolo26x.onnx"), task="detect")
    _ = det_m.predict([dummy], imgsz=512, device="cpu", verbose=False)
    print("[OK] YOLO26x ONNX detect smoke test passed.")

    pose_m = YOLO(str(ROOT / "models/onnx/yolo26x-pose.onnx"), task="pose")
    _ = pose_m.predict([dummy], imgsz=512, device="cpu", verbose=False)
    print("[OK] YOLO26x-pose ONNX pose smoke test passed.")

    print("\nAll v1.0 ONNX Python package dependencies and models verified!")


if __name__ == "__main__":
    main()
