"""Ask a local vision model what is being handled secretively, so it can be labelled."""
import base64, json, subprocess

from . import scoring

ASK = ("Is someone in this frame secretly or tensely handling an object (pulling it out, hiding it, "
       "building something with it)? Reply with JSON only: {\"object\": \"KEY\"} naming it in 1-3 words, "
       "or {\"object\": null}. If unsure, use null.")


def parse(text: str) -> str | None:
    try:
        name = json.loads(text[text.index("{"):text.rindex("}") + 1]).get("object")
    except (ValueError, AttributeError):
        return None
    name = " ".join(str(name or "").split()).upper()
    if name in ("", "NONE", "NULL") or len(name) > 24 or len(name.split()) > 3:
        return None
    return "".join(ch for ch in name if ch.isalnum() or ch in " -'") or None


def find(cfg: dict | None, src: str, start: float, dur: float, every: float = 4.0) -> list[tuple[float, str]]:
    """(seconds from clip start, object name) pairs. Empty without ai.vision_model."""
    c = cfg or {}
    model = str(c.get("vision_model") or "")
    if not model:
        return []
    url = str(c.get("base_url") or scoring.DEFAULT_BASE).rstrip("/") + "/chat/completions"
    head = {"Content-Type": "application/json"}
    if scoring.key_for(c):
        head["Authorization"] = f"Bearer {scoring.key_for(c)}"
    # A local thinking model spends a short budget on hidden reasoning and
    # returns no text unless thinking is switched off for this call.
    extra: dict = {}
    if scoring.is_local(c):
        base = str(c.get("base_url") or scoring.DEFAULT_BASE)
        if scoring._show_info(base, model).get("thinking"):
            extra["reasoning_effort"] = "none"
    found: list[tuple[float, str]] = []
    t = 1.0
    while t < dur - 1:
        r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{start + t:.2f}", "-i", src, "-frames:v", "1",
                            "-vf", "scale=640:-2", "-f", "image2pipe", "-vcodec", "mjpeg", "-"],
                           capture_output=True)
        if r.stdout:
            img = "data:image/jpeg;base64," + base64.b64encode(r.stdout).decode()
            try:
                body = scoring._post(url, {"model": model, "temperature": 0, "max_tokens": 40,
                                           **extra, "messages": [
                    {"role": "user", "content": [{"type": "text", "text": ASK},
                                                 {"type": "image_url", "image_url": {"url": img}}]}]},
                                     head, timeout=float(c.get("timeout") or 420))
                name = parse(body["choices"][0]["message"]["content"])
            except Exception as e:
                print(f"[objects] stopped: {e}")
                break
            if name and all(name != n for _t, n in found):
                found.append((t, name))
        t += every
    return found[:8]
