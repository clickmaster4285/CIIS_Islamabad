#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "[1/4] Creating Python virtual environment (.venv)..."
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip

echo "[2/4] Installing PyTorch (CUDA 12.4)..."
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124 || pip install torch torchvision

echo "[3/4] Installing v1.0 ONNX package dependencies..."
pip install -r requirements.txt

echo "[4/4] Verifying ONNX environment and models..."
python verify_env.py

echo ""
echo "Setup complete! Run the tracker with:"
echo "  source .venv/bin/activate && python run_live.py --config configs/local_dev.yaml --show"
