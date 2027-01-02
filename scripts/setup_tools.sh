#!/usr/bin/env bash
# Optional editing tools. Run once from the project root. Needs git, Python 3.10+, Node 22+, ffmpeg.
set -euo pipefail
mkdir -p tools
fetch() { [ -d "tools/$1" ] || git clone "https://github.com/$2" "tools/$1"; git -C "tools/$1" checkout -q "$3"; }
fetch video-use browser-use/video-use 43cfc566833548093455c9d4a46bd69913b7e552
fetch claude-video bradautomates/claude-video 03ceb42f7fa2c4439aca01752118044baabffb8f
python3 -m venv tools/venv
tools/venv/bin/pip install whisperx==3.8.6 elevenlabs==2.86.0
npm install --prefix tools hyperframes@0.10.40
echo "Done. Set ELEVENLABS_API_KEY to use ElevenLabs."
