@echo off
setlocal
cd /d "%~dp0"

echo [1/4] Creating Python virtual environment (.venv)...
python -m venv .venv
if errorlevel 1 (
    echo Failed to create .venv. Make sure Python 3.10+ is installed and in PATH.
    exit /b 1
)

call .venv\Scripts\activate.bat
python -m pip install --upgrade pip

echo [2/4] Installing PyTorch (CUDA 12.4)...
pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124
if errorlevel 1 (
    echo CUDA wheel install failed; trying default PyPI torch...
    pip install torch torchvision
)

echo [3/4] Installing v1.0 ONNX package dependencies...
pip install -r requirements.txt
if errorlevel 1 exit /b 1

echo [4/4] Verifying ONNX environment and models...
python verify_env.py
if errorlevel 1 exit /b 1

echo.
echo Setup complete! Run the tracker with:
echo   .venv\Scripts\activate ^&^& python run_live.py --config configs\local_dev.yaml --show
pause
