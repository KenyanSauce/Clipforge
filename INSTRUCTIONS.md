# Setup

## Download
1. Python 3.12: https://www.python.org/downloads/ (on Windows tick "Add to PATH")
2. FFmpeg: https://ffmpeg.org/download.html (must be on PATH)
3. Git: https://git-scm.com/downloads
4. Optional: Ollama https://ollama.com, then `ollama pull phi4-mini`, for AI titles and clip ranking
5. Optional: Node.js 22, only for HyperFrames in `scripts/setup_tools.sh`

## Install (in the project folder)
    pip install -r requirements.txt -r requirements-subtitles.txt -r requirements-posters.txt -r requirements-framing.txt

## Accounts and keys
- YouTube: run `python main.py serve`, open http://localhost:8787 and follow "Setup & accounts". The config expects an account called `dailysync`.
- Free Pexels key (B-roll): https://www.pexels.com/api/
- ElevenLabs key: only for the optional tool, not used by the pipeline.

## Use
    python main.py doctor            # check the setup
    PEXELS_API_KEY=yourkey python scripts/fetch_broll.py
    python main.py recaps --count 2  # render recaps
    python main.py once              # fetch and cut clips from sources
    python main.py serve             # watch and approve

Windows PowerShell: set the key first with `$env:PEXELS_API_KEY="yourkey"`.

## Publishing
`post.mode` is `manual`: nothing posts until you approve it. The GitHub Actions schedule cannot publish new clips in this mode. Change it to `auto` once you trust the output.

## Lengths
Highlight clips are 62–175 s (needs a long enough source). Recaps are about 60–75 s. Videos over 3 minutes are not Shorts.

## Story style (newest)
- Clips are 150–178 s, with a "POV" headline, two-line colour captions and black bars. Sources must be at least 150 s long.
- The headline is written from the dialogue by your AI model: run Ollama, or set an `AI_API_KEY` and `ai.base_url` / `ai.model` for better ones. Without a model there is no headline.
- Soundtrack: the original audio stays; add licensed `.mp3` files to `assets/music/` for a music bed.
- Recaps under 390 words are skipped (too short). Only The Godfather is long enough so far.
