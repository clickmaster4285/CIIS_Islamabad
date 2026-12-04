"""CLI entry point for Multi-Camera CCTV Movement Detection & OSNet-x1.0 ONNX Re-ID (v1.0).

Examples:
    # Run cameras configured in configs/local_dev.yaml with live display window
    python run_live.py --config configs/local_dev.yaml --show

    # Run 1..N live RTSP streams or MP4 videos directly from the command line
    python run_live.py --cameras rtsp://user:pass@192.168.1.50:554/Streaming/Channels/101 rtsp://user:pass@192.168.1.51:554/Streaming/Channels/101 --show

    # Run headless for 60 seconds and save alert clips, snapshots, and logs
    python run_live.py --config configs/local_dev.yaml --headless --duration 60
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from cctv_core import MultiGPUOrchestrator, PROJECT_ROOT, load_yaml_config


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Multi-Camera CCTV Movement Detection & OSNet-x1.0 ONNX Person Re-ID (v1.0)"
    )
    p.add_argument(
        "--config",
        type=str,
        default="configs/local_dev.yaml",
        help="Path to YAML config file (default: configs/local_dev.yaml).",
    )
    p.add_argument(
        "--cameras",
        nargs="*",
        default=None,
        help="Optional 1..N RTSP URLs or local video paths (overrides cameras list in config).",
    )
    p.add_argument(
        "--show",
        action="store_true",
        help="Show live OpenCV monitor window (press 'q' to stop). Default unless --headless is set.",
    )
    p.add_argument(
        "--headless",
        action="store_true",
        help="Run without opening a display window (recommended on servers).",
    )
    p.add_argument(
        "--duration",
        type=float,
        default=None,
        help="Optional max run duration in seconds (omit to run continuously until 'q' or EOF).",
    )
    p.add_argument(
        "--output-dir",
        type=str,
        default=None,
        help="Optional override for output directory (logs, alert_clips, snapshots).",
    )
    p.add_argument(
        "--cpu",
        action="store_true",
        help="Force CPU execution even if CUDA GPU is available.",
    )
    p.add_argument("--no-pose", action="store_true", help="Disable pose estimation model.")
    p.add_argument("--no-vehicles", action="store_true", help="Disable vehicle detection.")
    p.add_argument("--no-reid", action="store_true", help="Disable Person Re-ID.")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    cfg = load_yaml_config(args.config)

    if args.output_dir:
        cfg.setdefault("output", {})["output_dir"] = args.output_dir
    if args.cpu:
        cfg.setdefault("runtime", {})["force_cpu"] = True
    if args.no_pose:
        cfg.setdefault("detector", {})["use_pose"] = False
    if args.no_vehicles:
        cfg.setdefault("detector", {})["detect_vehicles"] = False
    if args.no_reid:
        cfg.setdefault("reid", {})["enabled"] = False

    raw_cams = list(args.cameras) if args.cameras else list(cfg.get("cameras", []))
    active_cams = MultiGPUOrchestrator.normalize_cameras(raw_cams)
    if not active_cams:
        raise SystemExit(
            "No cameras configured. Pass --cameras <rtsp_or_mp4> ... or populate cameras: in your YAML config."
        )

    scaled = MultiGPUOrchestrator.auto_scale_config(cfg, num_cameras=len(active_cams))
    live_cams = MultiGPUOrchestrator.normalize_cameras(
        active_cams,
        default_fps=scaled["analysis_fps"],
        default_max_w=scaled["max_frame_width"],
        default_save_ann=scaled["save_annotated_video"],
    )
    show_window = False if args.headless else (True if args.show or not args.headless else False)
    prefix = f"live_{len(live_cams)}cam_" if len(live_cams) > 1 else f"live_{live_cams[0]['camera_id']}_"

    print(f"Starting v1.0 ONNX pipeline for {len(live_cams)} camera(s)...")
    print("Auto-scaled settings:", json.dumps(scaled))

    summary = MultiGPUOrchestrator.run_all(
        app_cfg=cfg,
        cameras=live_cams,
        file_prefix=prefix,
        show_window=show_window,
        max_run_seconds=args.duration,
        display_max_width=scaled["display_max_width"],
        display_max_height=scaled["display_max_height"],
    )

    out_dir = Path(str(cfg["output"].get("output_dir", "outputs")))
    if not out_dir.is_absolute():
        out_dir = PROJECT_ROOT / out_dir
    logs_dir = out_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    summary_file = logs_dir / f"{prefix}summary.json"
    summary_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"Run complete. Summary saved to: {summary_file}")
    if summary.get("global_reid"):
        print("Cross-camera handoffs:", summary["global_reid"].get("handoff_count", 0))


if __name__ == "__main__":
    main()
