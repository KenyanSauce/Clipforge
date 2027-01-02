"""Original recap videos: our script, our voice, our motion graphics. No studio footage."""
import asyncio, json, re, subprocess, tempfile
from pathlib import Path

from .edit import AUDIO_ARGS, VIDEO_ARGS, probe_duration
from .highlight import _ass_t, _emphasise, clean_chunks

ROOT = Path(__file__).resolve().parent.parent
VOICE = "en-US-ChristopherNeural"


def load(path: Path | None = None) -> list[dict]:
    return json.loads(Path(path or ROOT / "recaps" / "scripts.json").read_text(encoding="utf-8"))


def copy_for(item: dict) -> dict:
    kind = "series" if "SeriesRecap" in item["tags"] else "movie"
    return {"title": f"{item['title']} Recap: {item['beats'][0][0].title()} ({item['year']})"[:90],
            "description": f"{item['title']} ({item['year']}) {kind} recap told start to finish. Spoilers ahead.",
            "hashtags": ["#" + t for t in item["tags"]] + ["#Shorts"]}


def speak(text: str, out: str, voice: str = VOICE) -> None:
    import edge_tts
    asyncio.run(edge_tts.Communicate(text, voice, rate="+0%").save(out))


def _ass(beats: list[tuple[str, str, float]], title: str) -> str:
    style = lambda n, f, size, col, al, mv: (
        f"Style: {n},{f},{size},{col},&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,1,0,1,6,3,{al},70,70,{mv},1\n")
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 0\n\n[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            + style("Top", "Anton", 84, "&H0000E6FF", 8, 150) + style("Cap", "Poppins ExtraBold", 100, "&H00FFFFFF", 2, 430)
            + "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    row = lambda a, b, s, t: f"Dialogue: 0,{_ass_t(a)},{_ass_t(b)},{s},,0,0,0,,{t}\n"
    total = sum(d for *_, d in beats)
    out, t = head + row(0, total, "Top", f"{title.upper()} • SPOILERS"), 0.0
    for _heading, text, dur in beats:
        words = text.split()
        weight = [len(w) + 2 for w in words]
        at, wts = t, []
        for w, n in zip(words, weight):
            end = at + dur * n / sum(weight)
            wts.append((w, at, end))
            at = end
        for c in clean_chunks(wts, max_words=4, max_chars=24):
            out += row(c[0][1], c[-1][2], "Cap", _emphasise([w for w, _a, _b in c], "&H00FFFFFF"))
        t += dur
    return out


def render(item: dict, out: str, tts=speak) -> str:
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        beats, audio = [], []
        for i, (heading, text) in enumerate(item["beats"]):
            mp3 = tmp / f"{i}.mp3"
            tts(text, str(mp3))
            dur = probe_duration(str(mp3)) + 0.25
            wav = tmp / f"{i}.wav"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(mp3), "-af", "apad", "-t", f"{dur:.3f}",
                            "-ar", "48000", "-ac", "2", str(wav)], check=True)
            beats.append((heading, text, dur))
            audio.append(wav)
        total = sum(b[2] for b in beats)
        (tmp / "t.ass").write_text(_ass(beats, item["title"]), encoding="utf-8")
        (tmp / "a.txt").write_text("".join(f"file '{a.as_posix()}'\n" for a in audio), encoding="utf-8")
        import shutil
        shutil.copytree(ROOT / "assets" / "fonts", tmp / "fonts")
        col = re.sub("#", "0x", item["color"])
        # run inside tmp so filter paths stay relative (Windows drive colons break filters)
        bg = f"gradients=s=540x960:r=30:d={total:.3f}:c0={col}:c1=0x07080c:speed=0.03"
        vf = (f"scale=1080:1920,vignette=PI/4,subtitles=t.ass:fontsdir=fonts,"
              f"drawbox=x=0:y=0:w=iw:h=14:color=black@0.5:t=fill[v0];"
              f"color=c=0xFFE600:s=1080x14:r=30:d={total:.3f}[bar];"
              f"[v0][bar]overlay=x='-W+W*t/{total:.3f}':y=0[v]")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", bg, "-f", "concat", "-safe", "0",
                        "-i", "a.txt", "-filter_complex", f"[0:v]{vf}", "-map", "[v]", "-map", "1:a",
                        "-af", "loudnorm=I=-14:TP=-2", "-t", f"{total:.3f}", *VIDEO_ARGS, *AUDIO_ARGS,
                        "-movflags", "+faststart", str(Path(out).resolve())], cwd=tmp, check=True)
    from . import broll
    broll.apply(str(Path(out).resolve()), every=6.0, hold=6.0, limit=40)
    return out


def queue(st, out_dir: str, count: int = 1, tts=speak, min_words: int = 390) -> list[str]:
    """Render up to `count` recaps not made yet and put them in the posting queue."""
    made = []
    for item in load():
        key = f"recap:{item['id']}"
        words = sum(len(t.split()) for _, t in item["beats"])
        if len(made) >= count or st.d.get(key, {}).get("edited") or words < min_words:
            continue
        out = str(Path(out_dir) / f"recap_{item['id']}.mp4")
        render(item, out, tts)
        st.mark_fetched(key, out)
        st.set_meta(key, title=item["title"], ai_copy=copy_for(item), content_type="recap", genre="movie")
        st.mark_edited(key, out)
        made.append(key)
    return made
