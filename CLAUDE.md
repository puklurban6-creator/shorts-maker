# AI Shorts Maker - notes for Claude Code

The owner works only from an iPhone (no computer) and speaks Slovenian - reply in Slovenian, keep steps phone-friendly.

## How the project is used
- Code is edited here (Claude Code / GitHub).
- Videos are made in **Google Colab** with `shorts_maker.ipynb` (stories) and `klipar.ipynb` (clips from the owner's long videos), which `git clone`/`git pull`s this repo, installs `requirements.txt` and runs `python main.py make ...`.
- So: every change must still work when run from the notebook. If you change commands, settings or file names, update `shorts_maker.ipynb` and `README.md` too.

## "Here is a link, make clips" (owner's main Klipar workflow)
When the owner sends a video link in chat, run Klipar HERE in the cloud session and send the clips back:
`GEMINI_API_KEY=proxy-injected SHORTS_OUTPUT_DIR=output python main.py clip "<link>" --own --count 5`
(install `requirements.txt` + `requirements-clip.txt` first). Then send the `.mp4` files and `upload_info.txt` with SendUserFile.
- The Gemini key is saved as a network secret on the cloud environment (proxy injects `Authorization: Bearer`), so the env var is only a placeholder.
- No GPU here: Whisper runs on CPU (`small`, or `base` over 40 min). For multi-hour VODs ask which part (`--from/--to`).
- YouTube blocks cloud IPs ("not a bot"): ask for the video as a Google Drive share link ("anyone with the link") - yt-dlp downloads it. Twitch/Kick work directly.
- Only for the owner's own videos (or with permission) - ask if unclear.

## Structure
- `main.py` - CLI: `setup`, `trends`, `make --genre X --count N --style "..."`
- `trends.py` - YouTube Data API, reads only titles/views (never downloads videos)
- `story.py` - writes ORIGINAL stories; providers: Gemini (free, default) -> Groq -> Anthropic -> OpenAI, or force with `LLM_PROVIDER`
- `voice.py` - free Edge TTS with word timings
- `images.py` - OpenAI images if key, else FREE Pollinations (no key), else plain generated backgrounds; force with `IMAGE_PROVIDER`
- `video.py` - FFmpeg: Ken Burns scenes, ASS subtitles, optional music, 1080x1920
- `clipper.py` - Klipar (`main.py clip SOURCE --own`): yt-dlp or local file -> faster-whisper transcript -> AI (story._ask) picks best-hook moments -> 9:16 clips (face crop / blurred bg) with ASS subs; extra deps in `requirements-clip.txt`
- `config.py` - keys from env / `.env`; `SHORTS_OUTPUT_DIR`, `SHORTS_HISTORY_FILE`, `SHORTS_MUSIC_DIR`, `SHORTS_CACHE_DIR` overrides

## Rules
- Never commit API keys or `.env` (add a `.gitignore` with `.env`, `output/`, `__pycache__/`, `history.json` if missing).
- Never add features that download, re-upload or copy other people's videos, audio or scripts. Trends are for inspiration only.
- Klipar is only for the owner's own videos (or with permission): keep the `--own` / `I_OWN_THIS_VIDEO` confirmation.
- Keep it free to run by default (Gemini + Edge TTS + generated images).
- To test Klipar without network: make a test video with ffmpeg + espeak-ng and monkeypatch `clipper.transcribe` (Whisper models come from HuggingFace).
- To test without paid keys: generate sample images with `images._fallback`, a sine-wave `voice.mp3` with ffmpeg, and call `video.build`.
