# Instructions for the coding agent

This folder is KenyanSauce/Clipforge at commit e838bdb plus an upgrade that is not yet on GitHub.

1. Clone the repository and check for commits newer than e838bdb. If there are any, do not copy files over them: apply `clipforge_upgrade.patch` with `git apply --3way` instead.
2. Otherwise copy this folder's contents over the clone (keep `.git`).
3. Run `pip install -r requirements.txt -r requirements-subtitles.txt -r requirements-posters.txt pytest`, then `python -m pytest -q`.
4. Show the owner the diff, then commit and push.

Do not add sources that download or repost studio films, TV episodes or other people's videos without permission.

Setup is in INSTRUCTIONS.md and clip sources are in SOURCES.md.

## Local AI (use it: the owner has models installed)
1. Run `ollama list`. If the owner uses another server, point `ai.base_url` at its OpenAI-compatible address.
2. For headlines and titles, set `ai.model` to the strongest installed text model and set `ai.auto_model` to false.
3. For object labels, set `ai.vision_model` to an installed model that reads images (for example a llava or qwen-vl model). Leave it "" if there is none; do not download one without asking.
4. Run one real source, show the owner the headline and labels, and let them judge the quality.

## For the owner
- `python main.py recaps --count 2` renders recaps and queues them (needs internet for the free voice). Publishing is set to manual: approve each one in the dashboard.
- B-roll: `PEXELS_API_KEY=... python scripts/fetch_broll.py`, or put your own clips in `assets/broll/`. With that folder empty, no B-roll is added.
- Optional editing tools: `bash scripts/setup_tools.sh`.
- New recaps: add entries to `recaps/scripts.json`.
