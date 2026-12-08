@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo Setting up Clean Filter for the first time. This downloads a few GB and takes a while...
  py -3.12 -m venv .venv || python -m venv .venv
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  rem faster-whisper pulls in the CPU onnxruntime; the GPU build has to win
  ".venv\Scripts\python.exe" -m pip uninstall -y onnxruntime
  ".venv\Scripts\python.exe" -m pip install --force-reinstall --no-deps onnxruntime-directml==1.24.4
)
if not exist "models\Kim_Vocal_2.onnx" (
  if not exist models mkdir models
  curl -L -o "models\Kim_Vocal_2.onnx" "https://github.com/TRvlvr/model_repo/releases/download/all_public_uvr_models/Kim_Vocal_2.onnx"
)
start "" ".venv\Scripts\pythonw.exe" app.py
