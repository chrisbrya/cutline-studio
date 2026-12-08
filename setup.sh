#!/bin/bash
# Sets up Cutline Studio on a Mac (or Linux).
set -e
cd "$(dirname "$0")"
if ! command -v ffmpeg >/dev/null || ! { command -v python3 >/dev/null && python3 -c 'import sys; sys.exit(sys.version_info < (3,10))'; }; then
  if command -v brew >/dev/null; then brew install ffmpeg python@3.12
  else echo "First install Homebrew from https://brew.sh, then run this again."; exit 1; fi
fi
PY=python3; command -v python3.12 >/dev/null && PY=python3.12
$PY -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q numpy pillow faster-whisper
.venv/bin/python reel.py doctor
echo "Downloading the Whisper speech model (about 150 MB, once)..."
.venv/bin/python -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8', download_root='.models')"
.venv/bin/python reel.py test
echo "Done. Open studio.html to start."
