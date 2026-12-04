"""RYC Comics Factory - makes original webtoon series automatically.

Each run:
  1. Starts a new series if fewer than `active_series` are in production.
  2. Writes + draws + letters the next episodes (story -> panels -> speech bubbles).
  3. Rebuilds docs/catalog.json with only the episodes whose release date has arrived.
Free APIs: Pollinations.ai (text + images). Optional secret POLLINATIONS_KEY for higher limits.
"""
import datetime
import hashlib
import io
import json
import os
import random
import re
import time
import urllib.parse

import requests
from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.abspath(__file__))
DOCS = os.path.join(ROOT, "docs")
STATE = os.path.join(ROOT, "state")
CFG = json.load(open(os.path.join(ROOT, "config.json"), encoding="utf-8"))
KEY = os.environ.get("POLLINATIONS_KEY", "").strip()
SITE = os.environ.get("SITE_URL", "").rstrip("/")
START = time.time()

SAFETY = ("All-ages content (rated 4+): no gore, no blood, no poison, no killing or death shown, no weapons hurting anyone, "
          "no sexual content, no profanity, no real people, "
          "no existing characters or franchises. Everything must be 100% original.")
LANG_NAMES = {"en": "English", "vi": "Vietnamese", "es": "Spanish", "fr": "French",
              "id": "Indonesian", "th": "Thai", "pt": "Portuguese"}


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def minutes_used():
    return (time.time() - START) / 60


def headers():
    h = {"User-Agent": "ryc-comics-factory/1.0"}
    if KEY:
        h["Authorization"] = f"Bearer {KEY}"
    return h


# ---------------------------------------------------------------- AI calls
TEXT_MODELS = CFG.get("text_models") or [CFG.get("text_model", "openai"), "openai-fast", "mistral", "deepseek", "qwen-coder"]
_model_i = 0


GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = CFG.get("gemini_models") or ["gemini-flash-latest", "gemini-2.5-flash", "gemini-2.0-flash"]
_gem_i = 0


def ask_gemini(system, user, json_mode, retries=8):
    global _gem_i
    for i in range(retries):
        model = GEMINI_MODELS[_gem_i % len(GEMINI_MODELS)]
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": 0.9}}
        if json_mode:
            body["generationConfig"]["responseMimeType"] = "application/json"
        try:
            r = requests.post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                              headers={"x-goog-api-key": GEMINI_KEY, "Content-Type": "application/json"},
                              json=body, timeout=240)
            if r.status_code == 404:
                log(f"gemini model {model} not found, trying next")
                _gem_i += 1
                continue
            if r.status_code == 429:
                log("gemini rate limit, waiting 60s")
                time.sleep(60)
                continue
            r.raise_for_status()
            return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
        except Exception as e:
            log("gemini retry", i + 1, model, str(e)[:200])
            time.sleep(10 * (i + 1))
    raise RuntimeError("Gemini API failed")


def ask_text(system, user, retries=8, json_mode=False):
    global _model_i
    if GEMINI_KEY:
        return ask_gemini(system, user, json_mode)
    for i in range(retries):
        model = TEXT_MODELS[_model_i % len(TEXT_MODELS)]
        body = {"model": model,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                "seed": random.randint(1, 10**6)}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            r = requests.post("https://text.pollinations.ai/openai",
                              headers={**headers(), "Content-Type": "application/json"}, json=body, timeout=240)
            if r.status_code in (400, 402, 403, 404):
                log(f"model {model} refused ({r.status_code}), trying next model")
                _model_i += 1
                time.sleep(3)
                continue
            r.raise_for_status()
            return r.json()["choices"][0]["message"]["content"]
        except Exception as e:
            log("text retry", i + 1, model, e)
            time.sleep(10 * (i + 1))
    raise RuntimeError("text API failed")


def show_models():
    log("text provider:", "Gemini" if GEMINI_KEY else "Pollinations")
    if GEMINI_KEY:
        return
    try:
        r = requests.get("https://text.pollinations.ai/models", headers=headers(), timeout=60)
        names = [m.get("name") for m in r.json() if isinstance(m, dict)]
        log("text models available:", names)
    except Exception as e:
        log("could not list models:", e)


def ask_json(system, user, tries=5):
    for _ in range(tries):
        txt = ask_text(system + "\nReply with ONLY valid JSON. No markdown, no comments. Keep it compact.",
                       user, json_mode=True)
        txt = re.sub(r"^```(json)?|```$", "", txt.strip()).strip()
        m = re.search(r"\{.*\}", txt, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except Exception as e:
                log("bad JSON, retrying:", e, "| length", len(txt))
    raise RuntimeError("could not get JSON from text API")


FAL_KEY = os.environ.get("FAL_KEY", "").strip()
FAL_MODEL = CFG.get("fal_model", "fal-ai/flux/schnell")
_fal_ok = bool(FAL_KEY)


def fal_image(prompt, seed, w, h):
    """Paid fast images on fal.ai (about $0.003 each with Flux Schnell)."""
    global _fal_ok
    r = requests.post(f"https://fal.run/{FAL_MODEL}",
                      headers={"Authorization": f"Key {FAL_KEY}", "Content-Type": "application/json"},
                      json={"prompt": prompt[:1800], "seed": seed, "num_images": 1,
                            "image_size": {"width": w // 16 * 16, "height": h // 16 * 16},
                            "enable_safety_checker": True, "output_format": "jpeg"},
                      timeout=180)
    if r.status_code in (401, 402, 403):
        _fal_ok = False
        log(f"fal.ai refused ({r.status_code}: {r.text[:150]}) - out of credit? Switching to free images.")
        raise RuntimeError("fal refused")
    r.raise_for_status()
    url = r.json()["images"][0]["url"]
    img = Image.open(io.BytesIO(requests.get(url, timeout=120).content)).convert("RGB")
    return img.resize((w, int(img.height * w / img.width)))


def make_image(prompt, seed, w, h, retries=6):
    if _fal_ok:
        for i in range(3):
            try:
                return fal_image(prompt, seed + i, w, h)
            except Exception as e:
                log("fal retry", i + 1, str(e)[:150])
                if not _fal_ok:
                    break
                time.sleep(5)
    out_h, h = h, int(h * 1.07)  # draw a bit taller, then cut off the bottom strip (removes the free-tier logo)
    for i in range(retries):
        q = urllib.parse.quote(prompt[:1400])
        url = (f"https://image.pollinations.ai/prompt/{q}?width={w}&height={h}&seed={seed}"
               f"&model={CFG.get('image_model', 'flux')}&nologo=true&private=true&safe=true")
        try:
            r = requests.get(url, headers=headers(), timeout=300)
            if r.status_code == 429:
                log("rate limited, waiting")
                time.sleep(30 * (i + 1))
                continue
            r.raise_for_status()
            img = Image.open(io.BytesIO(r.content)).convert("RGB")
            lo, hi = img.convert("L").getextrema()
            if img.width < 200 or hi - lo < 25:
                raise ValueError("blank or broken image")
            time.sleep(CFG.get("seconds_between_images", 6))
            img = img.resize((w, int(img.height * w / img.width)))
            return img.crop((0, 0, w, min(out_h, img.height)))
        except Exception as e:
            log("image retry", i + 1, e)
            seed += 7
            time.sleep(15 * (i + 1))
    raise RuntimeError("image API failed")


# ---------------------------------------------------------------- lettering
_fonts = {}


def get_font(size, lang):
    k = (size, lang)
    if k in _fonts:
        return _fonts[k]
    paths = []
    if lang in ("en", "es", "fr", "pt", "id"):
        paths.append(os.path.join(ROOT, "fonts", "comic.ttf"))
    paths += ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"]
    f = None
    for p in paths:
        if os.path.exists(p):
            try:
                f = ImageFont.truetype(p, size)
                break
            except Exception:
                pass
    _fonts[k] = f or ImageFont.load_default(size=size)
    return _fonts[k]


def wrap(draw, text, fnt, maxw):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=fnt) <= maxw:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def letter_panel(img, items, lang):
    """Draw narration boxes + speech bubbles. Adds white space on top if text won't fit."""
    if not items:
        return img
    W = img.width
    fnt = get_font(int(W * 0.036), lang)
    pad = int(W * 0.03)
    lh = int(fnt.size * 1.3)
    d0 = ImageDraw.Draw(img)
    boxes = []
    for it in items:
        txt = it["text"]
        lines = wrap(d0, txt, fnt, int(W * 0.62)) or [""]
        if it.get("who"):
            lines = [it["who"].upper() + ":"] + lines
        tw = max(d0.textlength(l, font=fnt) for l in lines)
        boxes.append((it, lines, int(tw + pad * 2), int(lh * len(lines) + pad * 1.4)))
    total = sum(b[3] + pad + 20 for b in boxes) + pad
    extra = max(0, total - int(img.height * 0.42))
    canvas = Image.new("RGB", (W, img.height + extra), "white")
    canvas.paste(img, (0, extra))
    d = ImageDraw.Draw(canvas)
    y = pad
    for k, (it, lines, bw, bh) in enumerate(boxes):
        x = pad if k % 2 == 0 else W - bw - pad
        if it["kind"] == "narration":
            d.rectangle([x, y, x + bw, y + bh], fill=(255, 244, 200), outline=(30, 30, 30), width=3)
        else:
            d.rounded_rectangle([x, y, x + bw, y + bh], radius=min(28, bh // 2),
                                fill="white", outline=(20, 20, 20), width=3)
            tx = x + bw // 3 if k % 2 == 0 else x + bw * 2 // 3
            d.polygon([(tx - 13, y + bh - 3), (tx + 13, y + bh - 3), (tx, y + bh + 22)], fill="white")
            d.line([(tx - 13, y + bh - 1), (tx, y + bh + 22), (tx + 13, y + bh - 1)], fill=(20, 20, 20), width=3)
        ty = y + int(pad * 0.7)
        for j, l in enumerate(lines):
            col = (170, 40, 90) if (j == 0 and it.get("who")) else (15, 15, 15)
            d.text((x + (bw - d.textlength(l, font=fnt)) / 2, ty), l, font=fnt, fill=col)
            ty += lh
        y += bh + pad + 20
    return canvas


def cover_with_title(img, title):
    W, H = img.size
    grad = Image.new("L", (1, 256))
    for i in range(256):
        grad.putpixel((0, i), int(max(0, i - 110) * 1.6))
    shade = Image.new("RGB", (W, H), (10, 5, 25))
    img = Image.composite(shade, img, grad.resize((W, H)))
    d = ImageDraw.Draw(img)
    fnt = get_font(int(W * 0.09), "vi")
    lines = wrap(d, title.upper(), fnt, int(W * 0.88))
    y = H - int(W * 0.06) - len(lines) * int(fnt.size * 1.15)
    for l in lines:
        x = (W - d.textlength(l, font=fnt)) / 2
        d.text((x, y), l, font=fnt, fill="white", stroke_width=4, stroke_fill=(0, 0, 0))
        y += int(fnt.size * 1.15)
    return img


def save_webp(img, path, q=72):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    img.save(path, "WEBP", quality=q, method=5)


# ---------------------------------------------------------------- state
def slug(t):
    s = re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")[:40] or "series"
    return f"{s}-{hashlib.md5(t.encode()).hexdigest()[:5]}"


def load_all():
    os.makedirs(STATE, exist_ok=True)
    out = []
    for f in sorted(os.listdir(STATE)):
        if f.endswith(".json"):
            out.append(json.load(open(os.path.join(STATE, f), encoding="utf-8")))
    return out


def save(s):
    p = os.path.join(STATE, s["id"] + ".json")
    tmp = p + ".tmp"
    json.dump(s, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, p)


def today():
    return datetime.date.today()


def release_date(s, n):
    start = datetime.date.fromisoformat(s["start_date"])
    extra = max(0, n - CFG["launch_episodes"])
    return start + datetime.timedelta(days=extra * CFG["release_every_days"])


# ---------------------------------------------------------------- series + episodes
def new_series(existing):
    used = {s["genre"] for s in existing}
    genres = [g for g in CFG["genres"] if g not in used] or CFG["genres"]
    genre = random.choice(genres)
    n = CFG["episodes_per_series"]
    log("Creating new series:", genre)
    bible = ask_json(
        "You are the head writer of a hit webtoon studio. " + SAFETY,
        json.dumps({
            "task": f"Create an original webtoon series bible. Genre: {genre}. "
                    f"The season will have {n} episodes. Give the season arc and the first 10 episode summaries "
                    "(strong hook in episode 1, cliffhanger every episode).",
            "avoid_titles": [s["bible"]["title"] for s in existing],
            "format": {
                "title": "catchy 2-5 word title",
                "logline": "one exciting sentence",
                "description": "2-3 sentence store description",
                "tags": ["3-5 short tags"],
                "characters": [{"name": "Name", "role": "role",
                                "look": "fixed visual description: age, hair, eyes, outfit, colors (used in every image)"}],
                "season_arc": "3-4 sentences: beginning, mid-season twist, ending",
                "episodes": ["10 one-sentence episode summaries, in order"]
            }
        }))
    bible["episodes"] = [str(e) for e in bible.get("episodes", [])][:n]
    bible["characters"] = bible.get("characters", [])[:6]
    if len(bible["episodes"]) < 3 or not bible["characters"]:
        raise RuntimeError("series bible too short")
    sid = slug(bible["title"])
    if any(x["id"] == sid for x in existing):
        sid += f"-{random.randint(100, 999)}"
    s = {"id": sid, "genre": genre, "bible": bible,
         "seed": random.randint(1000, 900000), "start_date": None,
         "episodes": [], "recaps": [], "created": today().isoformat()}
    looks = "; ".join(f"{c['name']}: {c['look']}" for c in bible["characters"][:3])
    img = make_image(f"{CFG['art_style']}. Webtoon cover art, dramatic hero pose. {looks}. "
                     "No text, no letters, no watermark.", s["seed"], 800, 1066)
    save_webp(cover_with_title(img, bible["title"]), os.path.join(DOCS, "series", s["id"], "cover.webp"), 82)
    save(s)
    return s


def translate(texts, lang):
    if not texts:
        return []
    res = ask_json(
        f"Translate comic dialogue into natural, casual {LANG_NAMES.get(lang, lang)}. Keep it short.",
        json.dumps({"lines": texts, "format": {"lines": ["same count, same order"]}}, ensure_ascii=False))
    out = res.get("lines", [])
    return out if len(out) == len(texts) else texts


def extend_outline(s):
    b, n = s["bible"], CFG["episodes_per_series"]
    have = len(b["episodes"])
    res = ask_json("You are the head writer of a hit webtoon studio. " + SAFETY, json.dumps({
        "series": b["title"], "logline": b.get("logline", ""), "season_arc": b.get("season_arc", ""),
        "characters": [c["name"] for c in b["characters"]],
        "story_so_far": b["episodes"][-10:],
        "task": f"Write one-sentence summaries for episodes {have + 1} to {min(have + 10, n)} of {n}. "
                "Cliffhanger every episode. Follow the season arc; the final episode ends the season.",
        "format": {"episodes": ["summaries in order"]}}))
    new = [str(e) for e in res.get("episodes", [])][:min(10, n - have)]
    if not new:
        raise RuntimeError("outline extension failed")
    b["episodes"] += new
    save(s)


def text_card(lines, W=800):
    """A dark story card drawn in code: series intro or 'Previously...' recap."""
    d0 = ImageDraw.Draw(Image.new("RGB", (W, 10)))
    blocks, y = [], 70
    for kind, txt in lines:
        f = get_font(int(W * (0.055 if kind == "h" else 0.04 if kind == "b" else 0.036)), "en")
        ls = wrap(d0, txt, f, int(W * 0.84))
        blocks.append((kind, f, ls))
        y += len(ls) * int(f.size * 1.35) + 26
    H = max(500, y + 50)
    img = Image.new("RGB", (W, H), (22, 14, 40))
    d = ImageDraw.Draw(img)
    y = 70
    for kind, f, ls in blocks:
        col = (255, 214, 102) if kind == "h" else (255, 255, 255) if kind == "b" else (215, 210, 235)
        for l in ls:
            d.text(((W - d.textlength(l, font=f)) / 2, y), l, font=f, fill=col)
            y += int(f.size * 1.35)
        y += 26
    return img


def make_episode(s, n):
    while len(s["bible"]["episodes"]) < n:
        extend_outline(s)
    b = s["bible"]
    P = CFG["panels_per_episode"]
    summary = b["episodes"][n - 1] if n - 1 < len(b["episodes"]) else "Continue the story."
    log(f"[{b['title']}] episode {n}: {summary}")
    chars = [{"name": c["name"], "role": c.get("role", "")} for c in b["characters"]]
    script = ask_json(
        "You are a top webtoon scriptwriter. Readers must ALWAYS understand who is who, where they are and what is "
        "happening, just from the pictures and the words. " + SAFETY,
        json.dumps({
            "series": b["title"], "logline": b.get("logline", ""), "characters": chars,
            "story_so_far": s["recaps"][-3:], "this_episode": summary, "episode_number": n,
            "rules": [
                f"Exactly {P} panels, telling ONE clear story from start to finish, in order.",
                "Use 2-4 scenes. Every panel names its scene's place and time of day; keep them the SAME for all panels in a scene.",
                "Start each new scene with a wide establishing panel and a narration caption that says where we are.",
                "Show every important action in a picture. Never skip from one event to another without showing how.",
                "Use narration captions to explain anything the picture cannot show (who someone is, what just happened, what a character feels).",
                "The first time a character appears, the narration or dialogue says their name.",
                "Dialogue: max 2 lines per panel, max 18 words each, natural and clear. Every line has a speaker from the character list.",
                "The last panel is a clear cliffhanger."],
            "format": {"title": "episode title", "recap": "2-3 sentence summary of what happened in this episode",
                       "panels": [{"place": "e.g. 'busy riverside lantern market'", "time": "morning|day|sunset|night",
                                   "shot": "wide|medium|close-up", "action": "exactly what we SEE, one clear moment, no text",
                                   "characters": ["names in the picture"], "narration": "caption or empty",
                                   "dialogue": [{"speaker": "name", "text": "line"}]}]}
        }))
    panels = [p for p in script.get("panels", []) if isinstance(p, dict)][:P]
    if len(panels) < 8:
        raise RuntimeError("script too short")
    looks = {c["name"]: c["look"] for c in b["characters"]}
    W = CFG["panel_width"]
    out_dir = os.path.join(DOCS, "series", s["id"], "en", f"ep{n:03d}")
    k = 0
    # opening card: series intro on ep 1, "Previously..." on later episodes
    if n == 1:
        lines = [("h", b["title"]), ("s", b.get("logline", ""))] + [("b", f"{c['name']}: {c.get('role', '')}") for c in b["characters"][:4]]
    else:
        lines = [("h", f"Episode {n}"), ("b", "Previously..."), ("s", " ".join(s["recaps"][-1:]))]
    k += 1
    save_webp(text_card(lines, W), os.path.join(out_dir, f"p{k:02d}.webp"))
    for i, p in enumerate(panels):
        names = [c for c in (p.get("characters") or []) if c in looks]
        who = " ".join(f"{c}: {looks[c]}." for c in names) or "No main characters in this shot."
        shot = str(p.get("shot", "medium"))
        h = 560 if "wide" in shot else 1000
        prompt = (f"{CFG['art_style']}. {shot} shot. Place: {p.get('place', '')}, {p.get('time', 'day')}. "
                  f"{p.get('action', p.get('scene', ''))}. {who} No text, no speech bubbles, no letters, no watermark.")
        img = make_image(prompt, s["seed"] + n * 100 + i, W, h)
        it = []
        if p.get("narration"):
            it.append({"kind": "narration", "text": str(p["narration"])})
        for dl in (p.get("dialogue") or [])[:2]:
            if isinstance(dl, dict) and dl.get("text"):
                it.append({"kind": "speech", "text": str(dl["text"]), "who": str(dl.get("speaker", ""))[:24]})
        k += 1
        save_webp(letter_panel(img, it, "en"), os.path.join(out_dir, f"p{k:02d}.webp"))
        log(f"  panel {i + 1}/{len(panels)}")
    if not s["start_date"]:
        s["start_date"] = today().isoformat()
    s["episodes"].append({"number": n, "title": script.get("title", f"Episode {n}"), "panels": k})
    s["recaps"].append(script.get("recap", summary))
    save(s)


# ---------------------------------------------------------------- catalog
def build_catalog(all_series):
    base = SITE or "."
    out = {"updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "languages": CFG["languages"], "series": []}
    for s in all_series:
        if not s["start_date"]:
            continue
        b, eps = s["bible"], []
        for e in s["episodes"]:
            rd = release_date(s, e["number"])
            if rd > today():
                continue
            pages = {lang: [f"{base}/series/{s['id']}/{lang}/ep{e['number']:03d}/p{i:02d}.webp"
                            for i in range(1, e["panels"] + 1)] for lang in CFG["languages"]}
            eps.append({"number": e["number"], "title": e["title"], "release_date": rd.isoformat(),
                        "free": e["number"] <= CFG["free_episodes"], "pages": pages})
        if not eps:
            continue
        upcoming = [e for e in s["episodes"] if release_date(s, e["number"]) > today()]
        out["series"].append({
            "id": s["id"], "title": b["title"], "genre": s["genre"], "logline": b.get("logline", ""),
            "description": b.get("description", ""), "tags": b.get("tags", []),
            "cover": f"{base}/series/{s['id']}/cover.webp",
            "total_planned": CFG["episodes_per_series"],
            "next_release": release_date(s, upcoming[0]["number"]).isoformat() if upcoming else None,
            "episodes": eps})
    out["series"].sort(key=lambda x: x["episodes"][-1]["release_date"], reverse=True)
    os.makedirs(DOCS, exist_ok=True)
    json.dump(out, open(os.path.join(DOCS, "catalog.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    log("catalog:", len(out["series"]), "series live")


# ---------------------------------------------------------------- publish to the RYC Comics app
RYC_KEY = os.environ.get("RYC_DEV_KEY", "").strip()
RYC_API = os.environ.get("RYC_API", "https://api.rycsite.com").rstrip("/")


def ryc_post(path, body):
    r = requests.post(RYC_API + path, headers={"Authorization": f"Bearer {RYC_KEY}", "Content-Type": "application/json"},
                      json=body, timeout=300)
    try:
        j = r.json()
    except Exception:
        j = {"error": r.text[:200]}
    if r.status_code >= 400 or j.get("error"):
        raise RuntimeError(f"{r.status_code} {j.get('error')}")
    return j


def publish_to_app(all_series):
    """Sends every released episode to RYC Comics (api.rycsite.com comic bot API) and makes it live."""
    if not RYC_KEY or not SITE:
        log("publish skipped: RYC_DEV_KEY not set")
        return
    sent = 0
    for s in all_series:
        if not s.get("start_date"):
            continue
        b = s["bible"]
        for e in s["episodes"]:
            n = e["number"]
            if e.get("published") or release_date(s, n) > today():
                continue
            pages = [f"{SITE}/series/{s['id']}/en/ep{n:03d}/p{i:02d}.webp" for i in range(1, e["panels"] + 1)]
            if n == 1:
                pages = [f"{SITE}/series/{s['id']}/cover.webp"] + pages
            try:  # files must already be on GitHub Pages (they go up at the end of the run that made them)
                if requests.head(pages[-1], timeout=30).status_code != 200:
                    continue
            except Exception:
                continue
            try:
                r = ryc_post("/store/dev/api/comic", {
                    "series": s["id"], "series_title": b["title"],
                    "series_desc": (b.get("description") or b.get("logline") or "")[:400],
                    "n": n, "title": e["title"], "pages": pages[:40],
                    "price": 0 if n <= CFG["free_episodes"] else CFG.get("gem_price", 40)})
                if r.get("status") != "live":
                    ryc_post("/store/dev/api/comic/approve", {"series": s["id"], "n": n})
                e["published"] = True
                save(s)
                sent += 1
                log(f"published to RYC Comics: {b['title']} ep {n}")
            except Exception as ex:
                log(f"publish failed {b['title']} ep {n}: {ex}")
                if "Bad key" in str(ex):
                    return
    log("published", sent, "episode(s) to the app")


# ---------------------------------------------------------------- preview page
PREVIEW_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>RYC Comics – Preview</title>
<style>
  body{margin:0;background:#111;color:#eee;font-family:-apple-system,system-ui,sans-serif}
  header{position:sticky;top:0;background:#1b1030;padding:12px 14px;display:flex;gap:10px;align-items:center;z-index:2}
  header b{flex:1;font-size:18px}
  button,select{background:#3a2370;color:#fff;border:0;border-radius:8px;padding:8px 12px;font-size:15px}
  .grid{display:grid;grid-template-columns:repeat(2,1fr);gap:12px;padding:12px}
  .card img{width:100%;border-radius:10px;display:block}
  .card div{font-size:14px;margin-top:6px}
  .ep{display:block;padding:14px;border-bottom:1px solid #222;color:#eee;text-decoration:none}
  .reader img{width:100%;max-width:800px;display:block;margin:0 auto 6px}
  p.note{padding:0 14px;color:#aaa;font-size:14px}
</style>
</head>
<body>
<header><button id="back" hidden>‹</button><b id="h">RYC Comics</b><select id="lang"></select></header>
<main id="m"><p class="note">Loading…</p></main>
<script>
let cat, lang = "en", stack = [];
const m = document.getElementById("m"), h = document.getElementById("h"), back = document.getElementById("back");
const esc = s => String(s).replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
function show(fn){ stack.push(fn); fn(); back.hidden = stack.length < 2; scrollTo(0,0); }
back.onclick = () => { stack.pop(); stack[stack.length-1](); back.hidden = stack.length < 2; };
function home(){
  h.textContent = "RYC Comics";
  if(!cat.series.length){ m.innerHTML = '<p class="note">No episodes released yet. The factory is working — check back soon.</p>'; return; }
  m.innerHTML = '<div class="grid">' + cat.series.map((s,i) =>
    `<div class="card" onclick="openSeries(${i})"><img src="${esc(s.cover)}" loading="lazy"><div>${esc(s.title)}<br><small>${s.episodes.length} eps</small></div></div>`).join("") + "</div>";
}
function openSeries(i){ show(() => {
  const s = cat.series[i]; h.textContent = s.title;
  m.innerHTML = `<p class="note">${esc(s.description)}</p>` + s.episodes.map((e,j) =>
    `<a class="ep" href="#" onclick="openEp(${i},${j});return false">Ep ${e.number}: ${esc(e.title)} ${e.free ? "" : "💎"}</a>`).join("") +
    (s.next_release ? `<p class="note">Next episode: ${s.next_release}</p>` : "");
});}
function openEp(i,j){ show(() => {
  const e = cat.series[i].episodes[j]; h.textContent = "Ep " + e.number;
  const pages = e.pages[lang] || e.pages.en;
  m.innerHTML = '<div class="reader">' + pages.map(p => `<img src="${esc(p)}" loading="lazy">`).join("") + "</div>";
});}
fetch("catalog.json?" + Date.now()).then(r => r.json()).then(c => {
  cat = c; const sel = document.getElementById("lang");
  sel.innerHTML = c.languages.map(l => `<option>${l}</option>`).join("");
  sel.onchange = () => { lang = sel.value; stack[stack.length-1](); };
  show(home);
}).catch(() => m.innerHTML = '<p class="note">No catalog yet. Run the factory once.</p>');
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- main
def main():
    show_models()
    log("image provider:", "fal.ai " + FAL_MODEL if FAL_KEY else "Pollinations (free)")
    if FAL_KEY:
        CFG["episodes_per_run"] = CFG.get("episodes_per_run_paid", 6)
    all_s = load_all()
    publish_to_app(all_s)
    in_prod = [s for s in all_s if len(s["episodes"]) < CFG["episodes_per_series"]]
    if len(in_prod) < CFG["active_series"] and len(all_s) < CFG["max_series"]:
        try:
            s = new_series(all_s)
            all_s.append(s)
            in_prod.append(s)
        except Exception as e:
            log("new series failed:", e)
    done = 0
    while done < CFG["episodes_per_run"] and in_prod and minutes_used() < CFG["max_minutes_per_run"]:
        s = min(in_prod, key=lambda x: len(x["episodes"]))
        try:
            make_episode(s, len(s["episodes"]) + 1)
            done += 1
        except Exception as e:
            log("episode failed:", e)
            break
        in_prod = [x for x in in_prod if len(x["episodes"]) < CFG["episodes_per_series"]]
    build_catalog(all_s)
    with open(os.path.join(DOCS, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(PREVIEW_HTML)
    log(f"done: {done} episode(s) in {minutes_used():.1f} min")


if __name__ == "__main__":
    main()
