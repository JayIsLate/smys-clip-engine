#!/bin/bash
# Double-click to start the SMYS app.
cd "$(dirname "$0")"
command -v ffmpeg >/dev/null || { echo "ffmpeg is missing. In Terminal run:  brew install ffmpeg"; read -p "press return to close"; exit 1; }
FF=/opt/homebrew/opt/ffmpeg-full/bin/ffmpeg; [ -x "$FF" ] || FF=/usr/local/opt/ffmpeg-full/bin/ffmpeg; [ -x "$FF" ] || FF=ffmpeg
if ! "$FF" -hide_banner -filters 2>/dev/null | grep -qw ass; then
  echo "Homebrew's plain ffmpeg has no caption support (libass). One-time fix, in a new Terminal window:"
  echo "    brew install ffmpeg-full"
  echo "Nothing else to link; the toolkit finds it on its own. Then press return here."
  read -p "press return to continue"
fi
if ! bash _toolkit/setup.sh; then echo "setup failed — paste the lines above into the chat"; read -p "press return to close"; exit 1; fi
PY="_toolkit/.venv-mac/bin/python3"; [ -x "$PY" ] || PY=python3
[ -f .env ] || echo "no .env yet — add GEMINI_API_KEY=... and ANTHROPIC_API_KEY=... to $(pwd)/.env"
echo "--- preflight"
if ! "$PY" _toolkit/smys.py doctor; then
  echo "preflight found problems (above). The app will still start; fix them before rendering, or paste this window into the chat."
fi
PORT=${SMYS_PORT:-8765}
( for i in $(seq 1 60); do sleep 1; curl -s -o /dev/null "http://127.0.0.1:$PORT/api/episodes" && { open "http://127.0.0.1:$PORT"; exit; }; done ) &
echo "SMYS app → http://127.0.0.1:$PORT   (leave this window open; close it to stop)"
"$PY" _toolkit/app/server.py
