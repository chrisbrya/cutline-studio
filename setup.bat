@echo off
cd /d "%~dp0"
where ffmpeg >nul 2>nul || winget install -e --id Gyan.FFmpeg
where python >nul 2>nul || winget install -e --id Python.Python.3.12
where ffmpeg >nul 2>nul || (echo Close this window, open a new one, and run setup again. & exit /b 1)
python -m venv .venv || exit /b 1
.venv\Scripts\pip install -q numpy pillow faster-whisper || exit /b 1
.venv\Scripts\python -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8', download_root='.models')" || exit /b 1
.venv\Scripts\python reel.py test || exit /b 1
echo Done. Open studio.html to start.
