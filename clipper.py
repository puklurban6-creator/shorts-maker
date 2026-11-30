"""Klipar: finds the best moments (strongest hook) in a long video and turns them
into vertical 1080x1920 Shorts.

Source: a local file (e.g. on Google Drive) or a link to YOUR OWN YouTube / Twitch /
Kick video. Only use videos you own or have permission to clip.

Steps: get video -> audio + loudness -> Whisper transcript (free, local)
-> AI picks moments with the best hook -> FFmpeg cuts 9:16 clips with subtitles.
"""
import array
import json
import re
import shutil
import subprocess
import wave
from datetime import datetime
from pathlib import Path

import config
import video

SR = 16000
CHUNK_CHARS = 60000  # transcript characters per AI request (long VODs are split)

SYSTEM = (
    "You are an expert YouTube Shorts editor. From the transcript of a long video "
    "(stream VOD, podcast, vlog, gameplay) you pick the moments that work best as "
    "standalone vertical Shorts. You care most about the first 2 seconds: the hook."
)

PROMPT = """Transcript of part of a video. Each line: [start-end seconds] text.
Lines marked (LOUD) are the loudest ~10% of the video (shouting, laughing, hype, action).
{extra}
Pick up to {k} of the BEST moments for YouTube Shorts.

Rules:
- Each clip is {min_len}-{max_len} seconds long. start/end are seconds from this transcript.
- It must START right on the hook: a surprising statement, bold claim, question, conflict,
  funny line or peak reaction. No greetings, no "so anyway", no slow setup.
- It must make sense without the rest of the video and END on a payoff
  (punchline, reveal, reaction, conclusion). Never cut in the middle of a sentence.
- Prefer moments with emotion, humor, tension, a story or a strong opinion.
- Clips must not overlap.
- title: catchy YouTube Shorts title, max 60 chars, same language as the video.
- hook: on-screen text for the first 3 seconds, max 6 words, same language as the video.
- hook_score: 1-10, how strongly the first 2 seconds stop the scroll.
- score: 1-10, how likely the whole clip performs well as a Short.

Return ONLY valid JSON:
{{"clips": [{{"start": 123.4, "end": 160.2, "title": "...", "hook": "...",
  "description": "1 sentence", "hashtags": ["#shorts", "..."],
  "hook_score": 8, "score": 7, "reason": "why it works"}}]}}

TRANSCRIPT:
{transcript}"""


# ---------- helpers ----------

def parse_time(t):
    """'90', '1:30' or '1:02:03' -> seconds."""
    if t is None or str(t).strip() == "":
        return None
    sec = 0.0
    for part in str(t).strip().split(":"):
        sec = sec * 60 + float(part)
    return sec


def _ffmpeg(args, cwd=None):
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], cwd=cwd,
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("FFmpeg failed:\n" + r.stderr[-2000:])


def _probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                          "-show_entries", "stream=width,height:format=duration",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True)
    d = json.loads(out.stdout)
    st = (d.get("streams") or [{}])[0]
    return st.get("width", 0), st.get("height", 0), float(d["format"]["duration"])


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40] or "video"


# ---------- 1. get the video ----------

def _is_url(s):
    return re.match(r"^https?://", s.strip()) is not None


def fetch(source, start=None, end=None):
    """Returns (video_path, title). Downloads links into the cache folder."""
    if not _is_url(source):
        p = Path(source).expanduser()
        if not p.exists():
            raise SystemExit(f"File not found: {p}")
        return p, p.stem

    import yt_dlp

    dl_dir = config.CACHE_DIR / "downloads"
    dl_dir.mkdir(parents=True, exist_ok=True)
    opts = {
        "format": "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/bv*[height<=1080]+ba/b[height<=1080]/b",
        "merge_output_format": "mp4",
        "outtmpl": str(dl_dir / "%(extractor)s-%(id)s.%(ext)s"),
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
    }
    if start is not None or end is not None:  # only download the part we need
        opts["download_ranges"] = yt_dlp.utils.download_range_func(
            None, [(start or 0, end or float("inf"))])
        opts["force_keyframes_at_cuts"] = True
        opts["outtmpl"] = str(dl_dir / f"%(extractor)s-%(id)s-{int(start or 0)}-{int(end or 0)}.%(ext)s")
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(source, download=False)
            path = Path(ydl.prepare_filename(info)).with_suffix(".mp4")
            if not path.exists():
                print("    downloading (this can take a while for long VODs)...")
                ydl.download([source])
    except Exception as e:
        raise SystemExit(
            f"Could not download the video: {e}\n"
            "Tip: YouTube blocks cloud servers (Colab too). Download your video in YouTube Studio, "
            "put it on Google Drive and use the Drive file (or its 'anyone with the link' share link).")
    if not path.exists():  # merged into another extension
        found = sorted(dl_dir.glob(path.stem + ".*"))
        if not found:
            raise SystemExit("Download finished but the file was not found.")
        path = found[0]
    return path, info.get("title") or path.stem


# ---------- 2. audio + loudness ----------

def extract_audio(src, wav, lo=0.0, hi=None):
    if not wav.exists():
        cut = (["-ss", f"{lo:.2f}"] if lo else []) + (["-to", f"{hi:.2f}"] if hi else [])
        _ffmpeg([*cut, "-i", str(src), "-vn", "-ac", "1", "-ar", str(SR), "-c:a", "pcm_s16le",
                 str(wav)])


def loudness(wav):
    """RMS loudness for every second of audio (pure Python, no numpy needed)."""
    out = []
    with wave.open(str(wav), "rb") as w:
        while True:
            frames = w.readframes(SR)
            if not frames:
                break
            a = array.array("h", frames)[::4]  # every 4th sample is plenty
            out.append((sum(x * x for x in a) / max(len(a), 1)) ** 0.5)
    return out


# ---------- 3. transcript ----------

def transcribe(wav, cache_file):
    if cache_file.exists():
        print("    (using saved transcript)")
        return json.loads(cache_file.read_text(encoding="utf-8"))

    from faster_whisper import WhisperModel

    device, compute = "cpu", "int8"
    try:
        import ctranslate2
        if ctranslate2.get_cuda_device_count() > 0:
            device, compute = "cuda", "float16"
    except Exception:
        pass
    with wave.open(str(wav), "rb") as w:
        minutes = w.getnframes() / SR / 60
    # GPU: best model. CPU: smaller model for long videos so it does not take hours.
    name = config.get("WHISPER_MODEL") or (
        "large-v3-turbo" if device == "cuda" else "small" if minutes < 40 else "base")
    print(f"    Whisper '{name}' on {device.upper()}"
          + ("" if device == "cuda" else " (slow - in Colab use Runtime -> Change runtime type -> T4 GPU)"))
    try:
        model = WhisperModel(name, device=device, compute_type=compute)
    except Exception as e:
        if device == "cpu":
            raise
        print(f"    GPU failed ({e}), using CPU...")
        model = WhisperModel("small", device="cpu", compute_type="int8")
    lang = config.get("WHISPER_LANGUAGE") or None
    import numpy as np  # comes with faster-whisper
    with wave.open(str(wav), "rb") as w:  # decode ourselves: avoids PyAV version problems
        audio = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
    segs, info = model.transcribe(audio, language=lang, word_timestamps=True,
                                  vad_filter=True, beam_size=1)
    print(f"    language: {info.language}")
    out = {"language": info.language, "segments": []}
    last = 0
    for s in segs:
        out["segments"].append({
            "start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip(),
            "words": [[round(w.start, 2), round(w.end, 2), w.word.strip()] for w in (s.words or [])],
        })
        if s.end - last > 300:
            last = s.end
            print(f"    ... {int(s.end // 60)} min transcribed")
    cache_file.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


# ---------- 4. pick the best moments ----------

def _loud_marks(segments, loud):
    if not loud:
        return set()
    thr = sorted(loud)[int(len(loud) * 0.9)]
    marks = set()
    for i, s in enumerate(segments):
        part = loud[int(s["start"]):int(s["end"]) + 1]
        if part and max(part) >= thr:
            marks.add(i)
    return marks


def _ai_pick(segments, loud, k, min_len, max_len, extra):
    import story

    marks = _loud_marks(segments, loud)
    lines = [f"[{s['start']:.1f}-{s['end']:.1f}] {s['text']}" + (" (LOUD)" if i in marks else "")
             for i, s in enumerate(segments)]
    chunks, cur = [], []
    for ln in lines:
        if cur and sum(len(x) + 1 for x in cur) + len(ln) > CHUNK_CHARS:
            chunks.append(cur)
            cur = cur[-15:]  # small overlap so moments on the border are not lost
        cur.append(ln)
    if cur:
        chunks.append(cur)

    found = []
    per_chunk = k if len(chunks) == 1 else max(3, k // len(chunks) + 2)
    for n, ch in enumerate(chunks, 1):
        if len(chunks) > 1:
            print(f"    AI is reading part {n}/{len(chunks)}...")
        prompt = PROMPT.format(k=per_chunk, min_len=min_len, max_len=max_len,
                               transcript="\n".join(ch),
                               extra=f"Extra wishes from the creator: {extra}\n" if extra else "")
        for _ in range(2):
            try:
                text = story._ask(prompt, SYSTEM)
                data = json.loads(text[text.find("{"):text.rfind("}") + 1])
                found += [c for c in data.get("clips", []) if "start" in c and "end" in c]
                break
            except Exception as e:
                print(f"    AI answer not usable ({str(e)[:120]}), retrying...")
    return found


def _loud_pick(segments, loud, k, min_len, max_len):
    """No AI key: windows with the most energy + talking, starting on a sentence."""
    if not segments:
        return []
    avg = sum(loud) / len(loud) if loud else 1
    cands = []
    target = (min_len + max_len) / 2
    for i, s in enumerate(segments):
        start, end, words = s["start"], s["end"], 0
        j = i
        while j < len(segments) and segments[j]["end"] - start <= max_len:
            end = segments[j]["end"]
            words += len(segments[j]["text"].split())
            if end - start >= target:
                break
            j += 1
        if end - start < min_len:
            continue
        part = loud[int(start):int(end) + 1] or [0]
        energy = (sum(sorted(part)[-5:]) / min(len(part), 5)) / (avg or 1)
        score = energy * 2 + words / (end - start)
        first = s["text"][:60]
        cands.append({"start": start, "end": end, "score": score,
                      "title": first, "hook": "", "hook_score": 0, "reason": "loud moment"})
    return cands


def _snap(c, words, min_len, max_len, total):
    """Move start/end onto word boundaries so no word is cut in half."""
    s, e = float(c["start"]), float(c["end"])
    if words:
        starts = [w[0] for w in words]
        ends = [w[1] for w in words]
        s = min(starts, key=lambda x: abs(x - s))
        e = min(ends, key=lambda x: abs(x - e))
    if e - s > max_len:
        e = max([x for x in (w[1] for w in words) if x - s <= max_len] or [s + max_len])
    if e - s < min_len:
        e = s + min_len
    c["start"], c["end"] = max(0.0, s - 0.15), min(total, e + 0.35)
    return c


def pick(transcript, loud, k, min_len, max_len, total, extra=""):
    segments = transcript["segments"]
    words = [w for s in segments for w in s["words"]]
    from story import has_key
    if has_key():
        cands = _ai_pick(segments, loud, k, min_len, max_len, extra)
        for c in cands:
            c["rank"] = float(c.get("hook_score", 5)) * 0.6 + float(c.get("score", 5)) * 0.4
    else:
        print("    no AI key - picking the loudest, most talkative moments")
        cands = _loud_pick(segments, loud, k, min_len, max_len)
        for c in cands:
            c["rank"] = c["score"]
    cands = [_snap(c, words, min_len, max_len, total) for c in cands
             if float(c["end"]) > float(c["start"])]
    chosen = []
    for c in sorted(cands, key=lambda c: -c["rank"]):
        if all(c["end"] <= o["start"] or c["start"] >= o["end"] for o in chosen):
            chosen.append(c)
        if len(chosen) >= k:
            break
    return sorted(chosen, key=lambda c: c["start"])


# ---------- 5. framing (where to crop) ----------

def face_center(src, start, end, w, h):
    """Horizontal center of a big face (talking head), or None. Needs OpenCV (built into Colab)."""
    try:
        import cv2
        det = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    except Exception:  # no OpenCV (or a version without it): use the blurred background
        return None
    cap = cv2.VideoCapture(str(src))
    xs, n = [], 10
    for i in range(n):
        cap.set(cv2.CAP_PROP_POS_MSEC, (start + (end - start) * (i + 0.5) / n) * 1000)
        ok, frame = cap.read()
        if not ok:
            continue
        small = cv2.resize(frame, (640, int(640 * frame.shape[0] / frame.shape[1])))
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        faces = det.detectMultiScale(gray, 1.1, 6, minSize=(50, 50))
        if len(faces):
            fx, fy, fw, fh = max(faces, key=lambda f: f[2] * f[3])
            if fw >= 640 * 0.08:  # ignore tiny facecams in a corner
                xs.append((fx + fw / 2) / 640)
    cap.release()
    if len(xs) < n * 0.4:
        return None
    xs.sort()
    return xs[len(xs) // 2] * w


def _vf(mode, w, h, cx):
    if w and h and w * 16 <= h * 9 + 1:  # already vertical
        return "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920"
    if mode == "crop":
        cw = int(h * 9 / 16) // 2 * 2
        x = int(min(max((cx if cx is not None else w / 2) - cw / 2, 0), w - cw))
        return f"crop={cw}:{h}:{x}:0,scale=1080:1920"
    # "blur": whole frame in the middle, blurred copy as background
    return ("split[a][b];[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,"
            "boxblur=10:2,scale=1080:1920,eq=brightness=-0.08[bg];"
            "[b]scale=1080:-2[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2")


# ---------- 6. render ----------

def render(src, c, words, out, mode, size, subs=True):
    w, h, _ = size
    s, e = c["start"], c["end"]
    dur = e - s
    m = mode
    cx = None
    if w and h and w * 16 <= h * 9 + 1:
        m = "vertical"
    elif mode == "auto":
        cx = face_center(src, s, e, w, h)
        m = "crop" if cx is not None else "blur"
    elif mode == "crop":
        cx = face_center(src, s, e, w, h)
    vf = _vf(m, w, h, cx)

    clip_words = [(a - s, b - s, t) for a, b, t in words if a >= s - 0.05 and b <= e + 0.05]
    subs_file = out.with_suffix(".ass")
    margin = 380 if m == "blur" else 460
    video.write_subs(clip_words if subs else [], dur, "", subs_file,
                     align=2, margin_v=margin, size=80, hook=c.get("hook"))
    vf += f",ass={subs_file.name}"
    _ffmpeg(["-ss", f"{s:.2f}", "-i", str(Path(src).resolve()), "-t", f"{dur:.2f}",
             "-filter_complex", f"[0:v]{vf}[v]", "-map", "[v]", "-map", "0:a?",
             "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-r", "30",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
             out.name], cwd=out.parent)
    subs_file.unlink(missing_ok=True)
    return m


# ---------- main entry ----------

def run(source, count=5, min_len=20, max_len=60, mode="auto", start=None, end=None,
        subs=True, extra=""):
    if not shutil.which("ffmpeg"):
        raise SystemExit("FFmpeg is not installed.")
    print("1/5 Getting the video...")
    src, title = fetch(source, start, end)
    downloaded_part = _is_url(source) and (start is not None or end is not None)
    w, h, total = _probe(src)
    print(f"    {title}  ({w}x{h}, {total / 60:.1f} min)")

    # a local file with a time range: only analyse that part (times stay absolute)
    lo = (start or 0.0) if not downloaded_part else 0.0
    hi = end if not downloaded_part and end else None
    cache = (config.CACHE_DIR / "clipper" /
             f"{_slug(src.stem)}-{int(src.stat().st_size)}-{int(lo)}-{int(hi or 0)}")
    cache.mkdir(parents=True, exist_ok=True)
    wav = cache / "audio.wav"

    print("2/5 Reading the audio...")
    extract_audio(src, wav, lo, hi)
    loud = [0.0] * int(lo) + loudness(wav)

    print("3/5 Transcribing speech (Whisper)...")
    tr = transcribe(wav, cache / "transcript.json")
    if lo:  # transcript times are relative to the cut audio
        for sg in tr["segments"]:
            sg["start"], sg["end"] = sg["start"] + lo, sg["end"] + lo
            sg["words"] = [[a + lo, b + lo, t] for a, b, t in sg["words"]]
    segs = tr["segments"]
    if not segs:
        raise SystemExit("No speech found in the video - nothing to clip.")

    print(f"4/5 Finding the {count} best moments...")
    moments = pick({"segments": segs}, loud, count, min_len, max_len, total, extra)
    if not moments:
        raise SystemExit("No good moments found. Try a longer video or shorter --min.")
    words = [w for s in tr["segments"] for w in s["words"]]

    work = config.OUTPUT_DIR / "clips" / f"{datetime.now():%Y%m%d-%H%M%S}-{_slug(title)}"
    work.mkdir(parents=True, exist_ok=True)
    print(f"5/5 Cutting {len(moments)} vertical clips...")
    info = []
    offset = start if downloaded_part and start else 0
    for i, c in enumerate(moments, 1):
        name = f"clip{i:02d}.mp4"
        used = render(src, c, words, work / name, mode, (w, h, total), subs)
        a, b = c["start"] + offset, c["end"] + offset
        print(f"    {name}: {_hms(a)}-{_hms(b)} ({b - a:.0f}s) [{used}]  {c.get('title', '')}")
        info.append(f"=== {name}  ({_hms(a)} - {_hms(b)} in the original) ===\n"
                    f"TITLE:\n{c.get('title', '')}\n\nDESCRIPTION:\n{c.get('description', '')}\n\n"
                    f"{' '.join(c.get('hashtags') or ['#shorts'])}\n\n"
                    f"HOOK: {c.get('hook', '')}   (hook {c.get('hook_score', '-')}/10, "
                    f"score {c.get('score', '-')}/10)\nWHY: {c.get('reason', '')}\n")
    (work / "upload_info.txt").write_text(
        "\n".join(info) + "\nREMINDER: only upload clips of videos you own or have permission to use.\n",
        encoding="utf-8")
    (work / "clips.json").write_text(json.dumps(moments, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
    print(f"Done: {work}\n")
    return work


def _hms(s):
    s = int(s)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
