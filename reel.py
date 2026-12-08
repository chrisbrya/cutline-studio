#!/usr/bin/env python3
"""Cutline Studio: the editing engine Claude drives. Run `reel.py -h` for commands."""
import argparse, difflib, hashlib, html, json, math, re, shutil, subprocess, sys, wave
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent
FPS = 30
GAPS = {"none": 1e9, "gentle": 0.9, "tight": 0.5, "very-tight": 0.28}
POPUPS = ["card", "stat", "list", "quote", "step", "lower-third", "cta", "versus", "check", "cross", "badge", "progress"]
ANIMS = ["pop", "rise", "slide", "fade"]
PHOTO = {".jpg", ".jpeg", ".png", ".webp"}


def die(msg):
    sys.exit("STOP: " + msg)


def run(cmd, **kw):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kw)
    if p.returncode:
        die(f"{cmd[0]} failed:\n{p.stderr[-1500:]}")
    return p


def load(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def save(p, d):
    Path(p).write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")


def probe(f):
    d = json.loads(run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", f]).stdout)
    v = next((s for s in d["streams"] if s["codec_type"] == "video"), None)
    if not v:
        die(f"{f} has no picture in it.")
    n, m = (int(x) for x in v.get("avg_frame_rate", "30/1").split("/"))
    return {"duration": float(d["format"].get("duration", 0)), "fps": n / m if m and n else 30.0,
            "width": v["width"], "height": v["height"], "hdr": v.get("color_transfer") in ("arib-std-b67", "smpte2084"),
            "audio": any(s["codec_type"] == "audio" for s in d["streams"])}


def project(name):
    p = ROOT / "projects" / name
    if not (p / "project.json").exists():
        die(f"No project called '{name}'. Run: reel.py list")
    return p


def asset(f):
    p = Path(f).expanduser()
    return p if p.is_absolute() else ROOT / p


# ---------- transcribing ----------
def transcribe(wav):
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        die("The Whisper speech engine is missing. Run setup again.")
    model = WhisperModel("base.en", device="cpu", compute_type="int8", download_root=str(ROOT / ".models"))
    segs, _ = model.transcribe(str(wav), word_timestamps=True, language="en", condition_on_previous_text=False)
    words = [w for s in segs for w in (s.words or [])]
    return [{"i": i, "w": w.word.strip(), "s": round(w.start, 3), "e": round(w.end, 3)} for i, w in enumerate(words)]


def get_wav(src, out):
    run(["ffmpeg", "-y", "-v", "error", "-i", src, "-vn", "-af", "aresample=async=1:first_pts=0", "-ac", 1, "-ar", 48000, "-c:a", "pcm_s16le", out])


def read_wav(f):
    import numpy as np
    with wave.open(str(f)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype("float32") / 32768


# ---------- the cut ----------
def segments(words, plan, audio):
    """Source ranges to keep, as whole frames. Never enters a removed word."""
    import numpy as np
    drop, gap = set(plan.get("drop_words", [])), GAPS[plan.get("cut", "tight")]
    kept = [w for w in words if w["i"] not in drop]
    if not kept:
        die("Every word is cut. Keep at least one.")
    hop = 480
    n = len(audio) // hop
    rms = np.sqrt((audio[:n * hop].reshape(n, hop) ** 2).mean(1) + 1e-12)
    loud = max(float(np.percentile(rms, 90)) * 0.12, 0.004)
    total = len(audio) / 48000
    runs, cur = [], [kept[0]]
    for a, b in zip(kept, kept[1:]):
        if b["i"] != a["i"] + 1 or b["s"] - a["e"] > gap:
            runs.append(cur)
            cur = []
        cur.append(b)
    runs.append(cur)
    out = []
    for r in runs:
        i0, i1 = r[0]["i"], r[-1]["i"]
        lo = words[i0 - 1]["e"] if i0 else 0
        hi = words[i1 + 1]["s"] if i1 + 1 < len(words) else total
        s, e = r[0]["s"] - 0.08, r[-1]["e"] + 0.10
        # speech engines often end a word early: keep going while there is still sound
        while e < r[-1]["e"] + 0.40 and int(e * 100) < n and rms[int(e * 100)] > loud:
            e += 0.01
        while s > r[0]["s"] - 0.25 and s > 0 and rms[min(int(s * 100), n - 1)] > loud:
            s -= 0.01
        s, e = min(max(s, lo, 0), r[0]["s"]), max(min(e, hi, total), min(r[-1]["e"], total))
        a, b = int(math.floor(s * FPS)), int(math.ceil(e * FPS))
        if out:
            a = max(a, out[-1][1])
        if b > a:
            out.append([a, b])
    if plan.get("cut") == "none" and not drop:
        out = [[0, int(total * FPS)]]
    return out


class Timeline:
    def __init__(self, segs):
        self.segs, self.length = segs, sum(b - a for a, b in segs)

    def out(self, t):
        """source seconds -> output frame (clamped into the nearest kept range)"""
        f, pos = t * FPS, 0
        for a, b in self.segs:
            if f < a:
                return pos
            if f <= b:
                return pos + int(round(f - a))
            pos += b - a
        return self.length

    def spans(self, words, item):
        a, b = int(item["from"]), int(item["to"])
        if not 0 <= a <= b < len(words):
            die(f"{item} points at words that don't exist (0-{len(words)-1}).")
        return self.out(words[a]["s"]), min(max(self.out(words[b]["e"]), self.out(words[a]["s"]) + 1), self.length)


def context(name):
    p = project(name)
    info, words, plan = load(p / "project.json"), load(p / "words.json"), load(p / "plan.json")
    audio = read_wav(p / "voice.wav")
    return p, info, words, plan, audio, Timeline(segments(words, plan, audio))


# ---------- checks ----------
def check_plan(p, info, words, plan, tl):
    bad, warn = [], []
    drop = set(plan.get("drop_words", []))
    for w in words:
        if w["i"] in drop:
            continue
        mid = (w["s"] + w["e"]) / 2 * FPS
        if not any(a <= mid <= b for a, b in tl.segs):
            bad.append(f"word {w['i']} '{w['w']}' is lost in the cut")
        if w["e"] - w["s"] > 1.5:
            warn.append(f"word {w['i']} '{w['w']}' lasts {w['e']-w['s']:.1f}s: listen to it, the timing may be off")
    for x in plan.get("popups", []):
        if x.get("type") not in POPUPS:
            bad.append(f"pop-up type '{x.get('type')}' doesn't exist. Use: {', '.join(POPUPS)}")
        if x.get("anim", "pop") not in ANIMS:
            bad.append(f"animation '{x.get('anim')}' doesn't exist. Use: {', '.join(ANIMS)}")
        if x.get("pos", "top") not in ("top", "middle", "low"):
            bad.append(f"pop-up position '{x.get('pos')}' doesn't exist. Use: top, middle, low")
        a, b = tl.spans(words, x)
        if b - a < 24:
            warn.append(f"pop-up '{x.get('text')}' shows only {(b-a)/FPS:.1f}s, too short to read")
    ranges = sorted(tl.spans(words, x) for x in plan.get("popups", []) if x.get("type") != "progress")
    for (a, b), (c, d) in zip(ranges, ranges[1:]):
        if c < b:
            bad.append(f"two pop-ups overlap at {c/FPS:.1f}s")
    br = sorted([(*tl.spans(words, x), x) for x in plan.get("broll", [])], key=lambda z: z[0])
    for k, (a, b, x) in enumerate(br):
        f = asset(x["file"])
        if not f.exists():
            bad.append(f"B-roll file not found: {f}")
        elif f.suffix.lower() not in PHOTO and probe(f)["duration"] - x.get("in", 0) < (b - a) / FPS - 0.05:
            bad.append(f"B-roll {f.name} is shorter than the {(b-a)/FPS:.1f}s it has to cover")
        if k and a < br[k - 1][1]:
            bad.append(f"two B-roll shots overlap at {a/FPS:.1f}s")
        if a < FPS:
            warn.append("B-roll covers the first second: viewers won't see your face on the hook")
    if plan.get("music") and not asset(plan["music"]["file"]).exists():
        bad.append(f"Music file not found: {plan['music']['file']}")
    if info["hdr"]:
        warn.append("this clip is HDR, so colours may look washed out. Film with HDR Video turned off")
    if tl.length > 90 * FPS:
        warn.append(f"the reel is {tl.length/FPS:.0f}s long")
    return bad, warn


def plan_hash(p):
    h = hashlib.sha256((p / "plan.json").read_bytes() + (p / "words.json").read_bytes() + (ROOT / "brand.json").read_bytes())
    return h.hexdigest()


# ---------- graphics ----------
class Graphics:
    def __init__(self, W, H, brand, words, plan, tl):
        from PIL import Image, ImageDraw, ImageFont
        self.Image, self.Draw, self.Font = Image, ImageDraw, ImageFont
        self.W, self.H, self.k = W, H, W / 1080
        self.brand, self.tl = brand, tl
        self.fonts, self.cards, self.cache = {}, {}, {}
        self.cap = plan.get("captions", {})
        self.keywords, self.fix = set(self.cap.get("keywords", [])), self.cap.get("fix", {})
        self.groups = self.group(words, set(plan.get("drop_words", []))) if self.cap.get("on", True) else []
        self.pops = [(x, *tl.spans(words, x)) for x in plan.get("popups", [])]
        self.trans = [(x, tl.out(words[int(x["at"])]["s"])) for x in plan.get("transitions", [])]
        logo = brand.get("logo")
        self.logo = None
        if logo and asset(logo).exists():
            self.logo = Image.open(asset(logo)).convert("RGBA")
            self.logo.thumbnail((self.px(150), self.px(150)))

    def px(self, v):
        return max(1, int(round(v * self.k)))

    def font(self, size):
        size = self.px(size)
        if size not in self.fonts:
            f = asset(self.brand.get("font") or "fonts/Poppins-Bold.ttf")
            self.fonts[size] = self.Font.truetype(str(f if f.exists() else ROOT / "fonts/Poppins-Bold.ttf"), size)
        return self.fonts[size]

    def group(self, words, drop):
        n, groups, cur = self.cap.get("words_per", 3), [], []
        for w in words:
            if w["i"] in drop:
                continue
            x = {"i": w["i"], "t": self.fix.get(str(w["i"]), w["w"]), "a": self.tl.out(w["s"]), "b": self.tl.out(w["e"])}
            if cur and (len(cur) >= n or x["a"] - cur[-1]["b"] > 12 or cur[-1]["t"][-1:] in ".?!"):
                groups.append(cur)
                cur = []
            cur.append(x)
        if cur:
            groups.append(cur)
        out = []
        for k, g in enumerate(groups):
            end = groups[k + 1][0]["a"] if k + 1 < len(groups) else self.tl.length
            out.append((g[0]["a"], min(end, g[-1]["b"] + 9), g))
        return out

    def wrap(self, text, font, width):
        lines, cur = [], ""
        for word in str(text).split():
            t = (cur + " " + word).strip()
            if cur and font.getlength(t) > width:
                lines.append(cur)
                t = word
            cur = t
        return lines + [cur]

    def ease(self, f, a, b, n=7):
        x = max(0.0, min(1.0, (f - a + 1) / n, (b - f) / 5))
        return 1 - (1 - x) ** 3

    def ink(self, color):
        r, g, b = (int(color.lstrip("#")[i:i + 2], 16) for i in (0, 2, 4))
        return "#111111" if 0.299 * r + 0.587 * g + 0.114 * b > 140 else "#FFFFFF"

    def captions(self, img, f):
        g = next((g for a, b, g in self.groups if a <= f < b), None)
        if not g:
            return
        up, size = self.cap.get("uppercase", False), self.cap.get("size", 84)
        texts = [x["t"].upper() if up else x["t"] for x in g]
        limit = self.W * 0.80
        while True:
            font = self.font(size)
            gap = font.getlength(" ")
            lines, cur, w = [], [], 0
            for x, t in zip(g, texts):
                tw = font.getlength(t)
                if cur and w + gap + tw > limit:
                    lines.append((cur, w))
                    cur, w = [], 0
                w += tw + (gap if cur else 0)
                cur.append((x, t, tw))
            lines.append((cur, w))
            if max(w for _, w in lines) <= limit or size <= 40:
                break
            size -= 6
        d = self.Draw.Draw(img)
        lh = int(self.px(size) * 1.18)
        y = int(self.H * self.cap.get("y", 0.66)) - lh * len(lines) // 2
        started = [x for x in g if x["a"] <= f]
        live = started[-1]["i"] if started else g[0]["i"]
        for line, w in lines:
            x0 = (self.W - w) / 2
            for x, t, tw in line:
                col = self.brand["primary"] if x["i"] == live or x["i"] in self.keywords else self.brand["light"]
                d.text((x0, y), t, font=font, fill=col, stroke_width=self.px(9), stroke_fill=self.brand["dark"])
                x0 += tw + gap
            y += lh

    def card(self, x):
        """Draw one pop-up, full size, on a transparent card."""
        key = json.dumps(x, sort_keys=True)
        if key in self.cards:
            return self.cards[key]
        px, B, kind = self.px, self.brand, x["type"]
        text, sub = str(x.get("text", "")), str(x.get("sub", ""))
        bg, fg = B["dark"], B["light"]
        if kind in ("cta", "badge", "step"):
            bg, fg = B["primary"], self.ink(B["primary"])
        rows = []  # (string, font size, colour)
        if kind == "stat":
            rows = [(text, 190, B["primary"])] + ([(sub, 46, fg)] if sub else [])
        elif kind == "list":
            rows = ([(sub, 44, B["primary"])] if sub else []) + [(f"{n}.  {t}", 50, fg) for n, t in enumerate(x.get("items", []), 1)]
        elif kind == "quote":
            rows = [("“" + text + "”", 54, fg)] + ([("— " + sub, 38, B["primary"])] if sub else [])
        elif kind == "step":
            rows = [(text, 62, fg)] + ([(sub, 42, fg)] if sub else [])
        elif kind == "versus":
            rows = [(text, 54, fg), ("vs", 40, B["primary"]), (sub, 54, B["primary"])]
        elif kind == "badge":
            rows = [(text, 48, fg)]
        else:
            rows = [(text, 58, fg)] + ([(sub, 40, B["primary"] if bg == B["dark"] else fg)] if sub else [])
        maxw, pad = int(self.W * 0.74), px(44)
        icon = px(100) if kind in ("check", "cross") else 0
        laid = []
        for s, size, col in rows:
            f = self.font(size)
            while max(f.getlength(t) for t in self.wrap(s, f, maxw - icon)) > maxw - icon and size > 24:
                size -= 4
                f = self.font(size)
            laid += [(t, f, col) for t in self.wrap(s, f, maxw - icon)]
        tw = int(max(f.getlength(t) for t, f, _ in laid))
        th = sum(int(f.size * 1.25) for _, f, _ in laid)
        w, h = tw + icon + pad * 2, max(th, icon) + pad * 2
        img = self.Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = self.Draw.Draw(img)
        d.rounded_rectangle((0, 0, w - 1, h - 1), radius=h // 2 if kind in ("badge", "cta") and len(laid) == 1 else px(28), fill=bg)
        if kind in ("lower-third", "quote"):
            d.rounded_rectangle((px(16), px(26), px(26), h - px(26)), radius=px(5), fill=B["primary"])
        if icon:
            cx, cy, r = pad + px(36), h // 2, px(40)
            d.ellipse((cx - r, cy - r, cx + r, cy + r), fill="#1FA463" if kind == "check" else "#E0413A")
            pts = [[(-18, 2), (-5, 16), (20, -14)]] if kind == "check" else [[(-15, -15), (15, 15)], [(-15, 15), (15, -15)]]
            for line in pts:
                d.line([(cx + px(abs(a)) * (1 if a > 0 else -1), cy + px(abs(b)) * (1 if b > 0 else -1)) for a, b in line], fill="white", width=px(10), joint="curve")
        y = (h - th) // 2
        left = kind in ("list", "lower-third", "quote", "check", "cross")
        for t, f, col in laid:
            d.text((pad + icon if left else (w - f.getlength(t)) / 2, y), t, font=f, fill=col)
            y += int(f.size * 1.25)
        self.cards[key] = img
        return img

    def popup(self, img, x, a, b, f):
        e = self.ease(f, a, b)
        if x["type"] == "progress":
            d = self.Draw.Draw(img)
            d.rectangle((0, 0, int(self.W * (f - a + 1) / (b - a)), self.px(14)), fill=self.brand["primary"])
            return
        c, anim = self.card(x), x.get("anim", "pop")
        if e <= 0:
            return
        y = {"top": 0.15, "middle": 0.45, "low": 0.54}[x.get("pos", "top")] * self.H
        cx, cy = self.W / 2, y
        if anim == "pop":
            s = 0.6 + 0.4 * e
            c = c.resize((max(1, int(c.width * s)), max(1, int(c.height * s))), self.Image.BILINEAR)
        elif anim == "rise":
            cy += self.px(140) * (1 - e)
        elif anim == "slide":
            cx -= self.W * (1 - e)
        if anim != "slide" and e < 1:
            c = c.copy()
            c.putalpha(c.getchannel("A").point(lambda v: int(v * e)))
        self.paste(img, c, int(cx - c.width / 2), int(cy - c.height / 2))

    def paste(self, img, c, x, y):
        sx, sy = max(0, -x), max(0, -y)
        if sx < c.width and sy < c.height and x < self.W and y < self.H:
            img.alpha_composite(c, (max(0, x), max(0, y)), (sx, sy))

    def frame(self, f):
        g = next(((a, [x["i"] for x in g if x["a"] <= f][-1:]) for a, b, g in self.groups if a <= f < b), None)
        ps = [(n, round(self.ease(f, a, b), 4), f if x["type"] == "progress" else 0) for n, (x, a, b) in enumerate(self.pops) if a <= f < b]
        ts = [(n, f - t) for n, (x, t) in enumerate(self.trans) if abs(f - t) < 5]
        key = repr((g, ps, ts))
        if self.cache.get("key") == key:
            return self.cache["bytes"]
        img = self.Image.new("RGBA", (self.W, self.H), (0, 0, 0, 0))
        for x, t in self.trans:
            if abs(f - t) < 5:
                al = int(255 * (1 - abs(f - t) / 5))
                kind = x.get("type", "flash")
                if kind == "wipe":
                    c = self.Image.new("RGBA", (self.W, self.H), self.brand["primary"])
                    self.paste(img, c, int(self.W * (f - t) / 5), 0)
                else:
                    rgb = (255, 255, 255) if kind == "flash" else (0, 0, 0)
                    img.alpha_composite(self.Image.new("RGBA", (self.W, self.H), rgb + (al,)))
        self.captions(img, f)
        for x, a, b in self.pops:
            if a <= f < b:
                self.popup(img, x, a, b, f)
        if self.logo:
            self.paste(img, self.logo, self.px(50), self.px(110))
        self.cache = {"key": key, "bytes": img.tobytes()}
        return self.cache["bytes"]


# ---------- rendering ----------
def build(name, W, H, out, crf, preset):
    import numpy as np
    p, info, words, plan, audio, tl = context(name)
    bad, _ = check_plan(p, info, words, plan, tl)
    if bad:
        die("Fix these first:\n- " + "\n- ".join(bad))
    tmp = p / "tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir()
    zooms = [(x, *tl.spans(words, x)) for x in plan.get("zooms", [])]
    broll = [(x, *tl.spans(words, x)) for x in plan.get("broll", [])]
    marks = {0, tl.length}
    pos, starts = 0, []
    for a, b in tl.segs:
        starts.append((pos, a))
        marks.add(pos)
        pos += b - a
    for _, a, b in zooms + broll:
        marks |= {a, b}
    marks = sorted(marks)
    fx, fy = plan.get("focus_x", 0.5), plan.get("focus_y", 0.35)
    src, listing = info["source"], []
    for n, (a, b) in enumerate(zip(marks, marks[1:])):
        br = next(((x, s) for x, s, e in broll if s <= a < e), None)
        z = next((x.get("scale", 1.15) for x, s, e in zooms if s <= a < e), 1.0)
        z = max(1.0, min(2.0, float(z)))
        if br:
            f = asset(br[0]["file"])
            if f.suffix.lower() in PHOTO:
                inp = ["-loop", 1, "-framerate", FPS, "-i", f]
            else:
                inp = ["-ss", br[0].get("in", 0) + (a - br[1]) / FPS, "-i", f]
            z, x0, y0 = 1.0, 0.5, 0.5
        else:
            o, s = [q for q in starts if q[0] <= a][-1]
            inp, x0, y0 = ["-ss", (s + a - o) / FPS, "-i", src], fx, fy
        w2, h2 = 2 * round(W * z / 2), 2 * round(H * z / 2)
        vf = (f"fps={FPS},scale={w2}:{h2}:force_original_aspect_ratio=increase,crop={W}:{H}:(iw-ow)*{x0}:(ih-oh)*{y0},"
              f"setsar=1,format=yuv420p,tpad=stop_mode=clone:stop_duration=2")
        piece = tmp / f"{n:04}.mp4"
        run(["ffmpeg", "-y", "-v", "error", *inp, "-an", "-vf", vf, "-frames:v", b - a, "-c:v", "libx264", "-preset", "ultrafast", "-crf", 14, "-video_track_timescale", 30000, piece])
        listing.append(f"file '{piece.name}'")
    (tmp / "list.txt").write_text("\n".join(listing))
    # voice: exact to the sample, with tiny fades so cuts don't click
    chunks, fade = [], np.linspace(0, 1, 240, dtype="float32")
    for a, b in tl.segs:
        need = (b - a) * 48000 // FPS
        c = audio[a * 48000 // FPS:][:need]
        c = np.pad(c, (0, need - len(c)))
        c[:240] *= fade
        c[-240:] *= fade[::-1]
        chunks.append(c)
    with wave.open(str(tmp / "voice.wav"), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(48000)
        w.writeframes((np.clip(np.concatenate(chunks), -1, 1) * 32767).astype("<i2").tobytes())
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", 0, "-i", tmp / "list.txt", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{W}x{H}", "-r", FPS, "-i", "-", "-i", tmp / "voice.wav"]
    fc = "[0:v][1:v]overlay=0:0:format=auto,format=yuv420p[v];[2:a]highpass=f=70,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000"
    secs = tl.length / FPS
    if plan.get("music"):
        cmd += ["-stream_loop", -1, "-i", asset(plan["music"]["file"])]
        fc += (f",asplit[a1][a2];[3:a]aresample=48000,loudnorm=I=-16,aresample=48000,volume={plan['music'].get('volume', 0.2)},atrim=0:{secs},afade=t=out:st={max(0, secs-1.2)}:d=1.2[m];"
               "[m][a2]sidechaincompress=threshold=0.03:ratio=6:attack=15:release=300[md];[a1][md]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.84:level=0[a]")
    else:
        fc += "[a]"
    cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "[a]", "-t", secs, "-c:v", "libx264", "-preset", preset, "-crf", crf, "-pix_fmt", "yuv420p", "-r", FPS, "-c:a", "aac", "-b:a", "192k", "-ar", 48000, "-movflags", "+faststart", out]
    gfx = Graphics(W, H, load(ROOT / "brand.json"), words, plan, tl)
    with open(tmp / "log.txt", "w+") as log:
        enc = subprocess.Popen([str(c) for c in cmd], stdin=subprocess.PIPE, stderr=log)
        try:
            for f in range(tl.length):
                enc.stdin.write(gfx.frame(f))
            enc.stdin.close()
        except BrokenPipeError:
            pass
        if enc.wait():
            die("The render failed:\n" + (tmp / "log.txt").read_text()[-1500:])
    got = probe(out)
    if abs(got["duration"] - secs) > 0.15:
        die(f"The finished file is {got['duration']:.2f}s but should be {secs:.2f}s.")
    shutil.rmtree(tmp)
    return tl


# ---------- commands ----------
def cmd_doctor(_):
    ok = True
    for t in ("ffmpeg", "ffprobe"):
        good = bool(shutil.which(t))
        ok &= good
        print(("OK      " if good else "MISSING ") + t)
    for mod in ("numpy", "PIL", "faster_whisper"):
        try:
            __import__(mod)
            print("OK     ", mod)
        except ImportError:
            ok = False
            print("MISSING", mod)
    sys.exit(0 if ok else 1)


def make_project(name, src, words):
    info = probe(src)
    if not info["audio"]:
        die("That video has no sound.")
    p = ROOT / "projects" / name
    if p.exists():
        die(f"A project called '{name}' already exists. Use --name to pick another.")
    tmp = p.with_name("." + name)
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    get_wav(src, tmp / "voice.wav")
    words = words or transcribe(tmp / "voice.wav")
    if not words:
        die("No speech was found in that video.")
    save(tmp / "words.json", words)
    save(tmp / "project.json", {"name": name, "source": str(Path(src).resolve()), **info})
    save(tmp / "plan.json", {"cut": "tight", "drop_words": [w["i"] for w in words if re.sub(r"\W", "", w["w"].lower()) in ("um", "uh", "umm", "uhh", "erm")],
         "captions": {"on": True, "words_per": 3, "y": 0.66, "keywords": [], "fix": {}}, "zooms": [], "popups": [], "broll": [], "transitions": [], "music": None, "focus_x": 0.5, "focus_y": 0.35})
    tmp.rename(p)
    return p


def cmd_new(a):
    src = Path(a.video).expanduser()
    src = src if src.exists() else ROOT / "inbox" / a.video
    if not src.exists():
        die(f"Can't find {a.video}")
    name = re.sub(r"[^a-z0-9]+", "-", (a.name or src.stem).lower()).strip("-") or "reel"
    make_project(name, src, load(a.words) if a.words else None)
    print(f"Project: {name}")
    cmd_words(argparse.Namespace(project=name))


def cmd_list(_):
    for p in sorted((ROOT / "projects").glob("*/project.json")):
        print(p.parent.name)


def cmd_words(a):
    words = load(project(a.project) / "words.json")
    line, prev = [], None
    for w in words:
        if prev and (w["s"] - prev["e"] > 0.5 or len(line) >= 12):
            print(" ".join(line))
            line = []
            if w["s"] - prev["e"] > 0.5:
                print(f"   ...{w['s']-prev['e']:.1f}s pause...")
        line.append(f"{w['i']}:{w['w']}")
        prev = w
    print(" ".join(line))


def cmd_check(a):
    p, info, words, plan, audio, tl = context(a.project)
    bad, warn = check_plan(p, info, words, plan, tl)
    print(f"Length: {info['duration']:.1f}s -> {tl.length/FPS:.1f}s, {len(tl.segs)-1} cuts")
    for k, items in (("FIX", bad), ("LOOK", warn)):
        for x in items:
            print(k, x)
    if not bad:
        print("Plan is OK.")
    sys.exit(1 if bad else 0)


def cmd_preview(a):
    p = project(a.project)
    build(a.project, 540, 960, p / "preview.mp4", 26, "ultrafast")
    save(p / "state.json", {"previewed": plan_hash(p)})
    review_page(a.project)
    secs = probe(p / "preview.mp4")["duration"]
    run(["ffmpeg", "-y", "-v", "error", "-i", p / "preview.mp4", "-vf", f"fps=18/{secs},scale=230:-2,tile=6x3", "-frames:v", 1, "-update", 1, p / "frames.jpg"])
    print(f"Look at: {p/'frames.jpg'}")
    print(f"Preview: {p/'preview.mp4'}\nReview room: {p/'review.html'}")


def cmd_approve(a):
    p = project(a.project)
    st = load(p / "state.json") if (p / "state.json").exists() else {}
    if st.get("previewed") != plan_hash(p):
        die("The plan changed since the last preview. Make a new preview first.")
    save(p / "state.json", {**st, "approved": plan_hash(p)})
    print("Approved.")


def cmd_render(a):
    p = project(a.project)
    st = load(p / "state.json") if (p / "state.json").exists() else {}
    if st.get("approved") != plan_hash(p):
        die("This plan isn't approved yet. Show the preview, wait for the OK, then run approve.")
    (ROOT / "finished").mkdir(exist_ok=True)
    out = ROOT / "finished" / f"{a.project}.mp4"
    n = 2
    while out.exists():
        out = ROOT / "finished" / f"{a.project}-v{n}.mp4"
        n += 1
    build(a.project, 1080, 1920, out, 18, "medium")
    out.with_suffix(".srt").write_text(srt(a.project), encoding="utf-8")
    print(f"Finished: {out}")


def cmd_verify(a):
    """Listen to the finished reel and compare it with the words that should be there."""
    p, info, words, plan, audio, tl = context(a.project)
    wav = p / "verify.wav"
    get_wav(a.file or p / "preview.mp4", wav)
    norm = lambda s: re.sub(r"[^a-z0-9']", "", s.lower())
    want = [norm(w["w"]) for w in words if w["i"] not in set(plan.get("drop_words", []))]
    got = [norm(w["w"]) for w in transcribe(wav)]
    wav.unlink()
    sm = difflib.SequenceMatcher(None, want, got, autojunk=False)
    match = sum(m.size for m in sm.get_matching_blocks())
    print(f"Heard {match} of {len(want)} words ({100*match/len(want):.0f}%).")
    for tag, i, j, k, l in sm.get_opcodes():
        if tag != "equal":
            print(f"LISTEN expected '{' '.join(want[i:j])}', heard '{' '.join(got[k:l])}'")


def srt(name):
    p, info, words, plan, audio, tl = context(name)
    g = Graphics(540, 960, load(ROOT / "brand.json"), words, {**plan, "captions": {**plan.get("captions", {}), "on": True}}, tl)
    ts = lambda f: "%02d:%02d:%02d,%03d" % (f // 108000, f // 1800 % 60, f // 30 % 60, f % 30 * 1000 // 30)
    return "".join(f"{n}\n{ts(a)} --> {ts(b)}\n{' '.join(x['t'] for x in q)}\n\n" for n, (a, b, q) in enumerate(g.groups, 1))


def cmd_export(a):
    """Premiere Pro project (XML) of the cuts, plus captions (SRT) for CapCut, Edits or Premiere."""
    p, info, words, plan, audio, tl = context(a.project)
    real = info["fps"]
    ntsc = abs(real - round(real)) > 0.005
    rate = lambda tb, nt: f"<rate><timebase>{tb}</timebase><ntsc>{'TRUE' if nt else 'FALSE'}</ntsc></rate>"
    src = Path(info["source"])
    full = (f'<file id="f1"><name>{html.escape(src.name)}</name><pathurl>file://localhost{quote("/" + src.as_posix().lstrip("/"))}</pathurl>{rate(round(real), ntsc)}'
            f'<duration>{int(info["duration"]*real)}</duration><media><video/><audio><channelcount>1</channelcount></audio></media></file>')
    tracks, used = {"v": "", "a": ""}, False
    for k in "va":
        pos = 0
        for n, (s, e) in enumerate(tl.segs):
            tracks[k] += (f'<clipitem id="{k}{n}"><name>{html.escape(src.name)}</name>{rate(round(real), ntsc)}<start>{pos}</start><end>{pos+e-s}</end>'
                          f'<in>{round(s/FPS*real)}</in><out>{round(e/FPS*real)}</out>{full if not used else "<file id=%sf1%s/>" % (chr(34), chr(34))}'
                          f'<sourcetrack><mediatype>{"video" if k == "v" else "audio"}</mediatype><trackindex>1</trackindex></sourcetrack></clipitem>')
            used, pos = True, pos + e - s
    xml = (f'<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE xmeml><xmeml version="4"><sequence><name>{html.escape(a.project)}</name><duration>{tl.length}</duration>{rate(30, False)}'
           f'<media><video><format><samplecharacteristics>{rate(30, False)}<width>1080</width><height>1920</height></samplecharacteristics></format><track>{tracks["v"]}</track></video>'
           f'<audio><track>{tracks["a"]}</track></audio></media></sequence></xmeml>')
    out = ROOT / "finished"
    (out / f"{a.project}.xml").write_text(xml, encoding="utf-8")
    (out / f"{a.project}.srt").write_text(srt(a.project), encoding="utf-8")
    print(f"Exported: {out/(a.project+'.xml')} and .srt")


def cmd_study(a):
    """Measure a reference video's pacing. Only its style is used, never its footage, words or music."""
    f = Path(a.video).expanduser()
    info = probe(f)
    p = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(f), "-vf", "select='gt(scene,0.25)',showinfo", "-an", "-f", "null", "-"], capture_output=True, text=True)
    cuts = [float(x) for x in re.findall(r"pts_time:([\d.]+)", p.stderr)]
    d = ROOT / "projects" / ".study"
    d.mkdir(parents=True, exist_ok=True)
    sheet = d / (f.stem + "-frames.jpg")
    run(["ffmpeg", "-y", "-v", "error", "-i", f, "-vf", f"fps=12/{max(info['duration'], 1)},scale=270:-2,tile=6x2", "-frames:v", 1, "-update", 1, sheet])
    res = {"seconds": round(info["duration"], 1), "shot_changes": [round(c, 2) for c in cuts], "shot_changes_per_minute": round(len(cuts) * 60 / max(info["duration"], 1), 1), "look_at": str(sheet)}
    if info["audio"] and not a.no_words:
        get_wav(f, d / "w.wav")
        w = transcribe(d / "w.wav")
        res["words_per_minute"] = round(len(w) * 60 / max(info["duration"], 1))
        res["longest_pause"] = round(max([y["s"] - x["e"] for x, y in zip(w, w[1:])] or [0]), 2)
        res["beats_for_structure_only"] = " ".join(f"[{x['s']:.0f}s] {x['w']}" if n % 12 == 0 else x["w"] for n, x in enumerate(w))
    print(json.dumps(res, indent=1))


def review_page(name):
    p, info, words, plan, audio, tl = context(name)
    fix, drop = plan.get("captions", {}).get("fix", {}), set(plan.get("drop_words", []))
    data = [{"i": w["i"], "t": fix.get(str(w["i"]), w["w"]), "s": tl.out(w["s"]) / FPS, "cut": w["i"] in drop} for w in words]
    page = (ROOT / "review-template.html").read_text(encoding="utf-8")
    js = json.dumps({"project": name, "words": data}).replace("<", "\\u003c")
    (p / "review.html").write_text(page.replace("/*DATA*/null", js), encoding="utf-8")


def cmd_test(_):
    """Five second test: proves this computer can cut, caption and render."""
    d = ROOT / "projects" / "setup-test"
    shutil.rmtree(d, ignore_errors=True)
    src = ROOT / "projects" / ".setup-test.mp4"
    src.parent.mkdir(exist_ok=True)
    run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=5", "-f", "lavfi", "-i", "sine=f=220:d=5", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", src])
    t = "Your studio is working. Now film something good.".split()
    words = [{"i": i, "w": w, "s": 0.2 + i * 0.55, "e": 0.65 + i * 0.55} for i, w in enumerate(t)]
    p = make_project("setup-test", src, words)
    plan = load(p / "plan.json")
    plan.update(cut="none", popups=[{"type": "check", "from": 0, "to": 3, "text": "All set", "pos": "top", "anim": "pop"}], zooms=[{"from": 4, "to": 7, "scale": 1.2}])
    save(p / "plan.json", plan)
    build("setup-test", 540, 960, p / "preview.mp4", 26, "ultrafast")
    print(f"Test render worked: {p/'preview.mp4'}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sp = ap.add_subparsers(dest="cmd", required=True)
    for n in ("doctor", "test", "list"):
        sp.add_parser(n)
    q = sp.add_parser("new")
    q.add_argument("video"), q.add_argument("--name"), q.add_argument("--words", help="use this word-timing JSON instead of Whisper")
    for n in ("words", "check", "preview", "approve", "render", "export", "verify"):
        q = sp.add_parser(n)
        q.add_argument("project")
        if n == "verify":
            q.add_argument("--file")
    q = sp.add_parser("study")
    q.add_argument("video"), q.add_argument("--no-words", action="store_true")
    a = ap.parse_args()
    globals()["cmd_" + a.cmd](a)


if __name__ == "__main__":
    main()
