# Multi-Camera CCTV Movement Detection & Person Re-ID — v1.0 ONNX Python Package

**Release:** `v1.0-onnx` (Standalone Python CLI — OSNet-x1.0 ONNX + Core v1 Re-ID Logic, zero Jupyter required)  
**Roadmap Note:** This handover packages the verified **v1.0** baseline using ONNX-exported `yolo26x`, `yolo26x-pose`, and `osnet_x1_0_msmt17`. The upgraded **v2.0** Re-ID backbone and multi-view cross-camera matching enhancements are tracked separately for the v2 release.

---

## Included Files
- `run_live.py` — Command-line runner for 1..N live RTSP feeds or local video files
- `cctv_core.py` — Standalone Core v1 engine (NVDEC/OpenCV decode, batched ONNX YOLO+Pose, ByteTrack, OSNet-x1.0 ONNX Re-ID, `MotionAnalyzer`, real-time alert clips & JSONL/CSV logging)
- `models/onnx/yolo26x.onnx` — Dynamic-shape ONNX human + vehicle detector (opset 17, FP32)
- `models/onnx/yolo26x-pose.onnx` — Dynamic-shape ONNX 17-keypoint pose estimator (opset 17, FP32)
- `models/onnx/osnet_x1_0_msmt17.onnx` — Dynamic-batch ONNX OSNet-x1.0 Person Re-ID backbone (`512-D`, opset 17)
- `configs/local_dev.yaml`, `configs/l4_server_50cam.yaml` — Pre-wired to `models/onnx/*.onnx`
- `data/sample_videos/` — Synthetic test video + ground truth for offline verification
- `setup_windows.bat` / `setup_linux.sh` / `environment.yml` / `requirements.txt` / `verify_env.py`

---

## Setup on Target Machine

### Option A: Windows 1-Click Setup
1. Install **Python 3.11** (check *Add python.exe to PATH*).
2. Double-click **`setup_windows.bat`** (creates `.venv`, installs dependencies, and runs `verify_env.py`).

### Option B: Linux / GPU Server
```bash
chmod +x setup_linux.sh
./setup_linux.sh
```
> **GPU Acceleration Tip:** On NVIDIA GPU servers (CUDA 12.x), install `onnxruntime-gpu` instead of `onnxruntime` so all three `.onnx` models run on `CUDAExecutionProvider` automatically (`provider: auto`).

---

## Running Live Cameras
```bash
# 1) Verify installation and ONNX models
python verify_env.py

# 2) Run using cameras defined in configs/local_dev.yaml
python run_live.py --config configs/local_dev.yaml --show

# 3) Or pass 1..N live RTSP links directly (escape '@' in passwords as '%40')
python run_live.py --cameras \
  "rtsp://admin:Pass%40123@192.168.1.50:554/Streaming/Channels/101" \
  "rtsp://admin:Pass%40123@192.168.1.51:554/Streaming/Channels/101" \
  --show

# 4) Headless server run (no GUI window, logs + alert clips + snapshots saved to outputs/)
python run_live.py --config configs/l4_server_50cam.yaml --headless
```
Press **`q`** inside the live monitor window to stop cleanly and flush all alert clips and logs.
