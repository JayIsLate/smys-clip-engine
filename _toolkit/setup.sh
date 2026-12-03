#!/usr/bin/env bash
# Run at the start of every session. Installs the Python deps the toolkit needs and points model caches
# at the drive so nothing re-downloads.
#   On a Mac: everything goes into a private environment on the drive (_toolkit/.venv-mac), because
#   Homebrew's Python refuses system-wide installs. Nothing on the Mac itself is touched.
#   In the Claude shell (Linux): installs into that disposable VM as before.
set -e
TK="$(cd "$(dirname "$0")" && pwd)"
export HF_HOME="$TK/.cache"
mkdir -p "$HF_HOME"
PKGS=(faster-whisper numpy pillow fastapi "uvicorn[standard]" python-multipart pypdf "opencv-python-headless<5")

if [ "$(uname)" = "Darwin" ]; then
  VENV="$TK/.venv-mac"
  if [ ! -x "$VENV/bin/python3" ]; then
    echo "creating private Python environment at $VENV (one time)"
    python3 -m venv "$VENV"
  fi
  PY="$VENV/bin/python3"
  if ! "$PY" -c "import faster_whisper, numpy, PIL, fastapi, uvicorn, pypdf, cv2" 2>/dev/null; then
    echo "installing toolkit packages into $VENV (one time, a few minutes)…"
    "$PY" -m pip install -q --upgrade pip >/dev/null
    "$PY" -m pip install -q "${PKGS[@]}" 2>&1 | grep -v -i warning || true
  fi
  export PATH="$VENV/bin:$PATH"
else
  need=()
  python3 -c "import faster_whisper" 2>/dev/null || need+=(faster-whisper)
  python3 -c "import numpy" 2>/dev/null || need+=(numpy)
  python3 -c "import PIL" 2>/dev/null || need+=(pillow)
python3 -c "import cv2" 2>/dev/null || need+=("opencv-python-headless<5")
  python3 -c "import fastapi, uvicorn, pypdf" 2>/dev/null || need+=(fastapi "uvicorn[standard]" python-multipart pypdf)
  if [ ${#need[@]} -gt 0 ]; then
    echo "installing: ${need[*]}"
    pip3 install -q --no-warn-script-location "${need[@]}" 2>&1 | grep -v -i warning || true
  fi
fi

for t in ffmpeg ffprobe; do
  command -v $t >/dev/null || { echo "MISSING: $t  → on a Mac run:  brew install ffmpeg"; exit 1; }
done
fc-match "Liberation Sans:bold" 2>/dev/null | grep -qi liberation || echo "note: Liberation Sans not found; captions use the fallback font (brew install --cask font-liberation to add it)"
echo "toolkit ready  (python: $(command -v python3); HF_HOME=$HF_HOME)"
