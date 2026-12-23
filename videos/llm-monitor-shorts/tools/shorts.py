"""Shorts pipeline: several 9:16 shorts cut from one horizontal talking-head video.

  python3 tools/shorts.py edits              edits/<id>.json for every short (cuts, framing, captions, hook, logo, thumbnail)
  python3 tools/shorts.py footage [id ...]   per-short footage cropped on the speaker: assets/<id>.mp4 (render) + editor/media/<id>.mp4 (editor)
  python3 tools/shorts.py build <id>         index.html + assets/soundtrack-<id>.wav for one short (then npx hyperframes render)
  python3 tools/shorts.py render [id ...]    build + render every short to renders/
  python3 tools/shorts.py editor             editor/ (index.html, edits.json, fonts, media) to publish as the editing page

Inputs: project.json ("shorts": passages in play order, hook / title / thumbnail texts; "corrections" of the transcript),
tools/transcript.json (faster-whisper words) and tools/track.json (camera shots + face positions, tools/track.py).

Framing: the source is 16:9 (3840x2160). For each camera shot the crop is centred on the speaker's face; the footage
keeps a margin on each side (1440x1920 for a 1080x1920 frame) so the framing can be nudged per clip ("dx", -1..1).
Times in an edit are SOURCE seconds; footage time = source time - footage.t0.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import make_edit as ME  # noqa: E402  (phrases / tokens / line breaking, configured by project.json)

ME.STOP |= {"si", "quand", "mais", "car", "dont", "où", "lui", "leur", "leurs", "tel", "telle", "ces", "aux"}

P = json.load(open(ROOT / "project.json"))
BRAND = json.load(open(ROOT / "tools" / "brands.json"))[P.get("brand", "llm-monitor")]
TRACK = json.load(open(ROOT / "tools" / "track.json"))
SRC = (ROOT / P["source"]).resolve()
W, H, FPS = P["canvas"]["w"], P["canvas"]["h"], P["canvas"]["fps"]
FW, FH = P["footage"]["w"], P["footage"]["h"]
SW, SH = 3840, 2160                      # source frame
CROP_W = round(FW * SH / FH)             # source pixels kept around the face (1620)
SR = 48000
MINT, GREEN, INK = "#2EBE9B", "#117D67", "#0E1A17"
SRC_DUR = TRACK["frames"] / TRACK["fps"]


# ------------------------------------------------------------------ transcript
def words():
    """Words with times; quotes dropped, punctuation glued to the word before, corrections applied.
    Zero-length words are kept: in this transcript they are real words Whisper squeezed (« qu'on », « Il faut savoir »)."""
    out = []
    for seg in json.load(open(ROOT / "tools" / "transcript.json")):
        for w in seg["words"]:
            t = w["w"].strip().replace("«", "").replace("»", "").strip()
            if not t:
                continue
            if out and (t[0] in "'’-" or out[-1]["w"].endswith("'") or all(ch in "!?.,;:…" for ch in t)):
                if t[0] in "?!:;" and not out[-1]["w"].endswith("\u00a0"):
                    t = "\u00a0" + t   # French spacing before ? ! : ;
                out[-1]["w"] += t
                out[-1]["e"] = max(out[-1]["e"], w["e"])
                continue
            out.append({"w": t, "s": w["s"], "e": max(w["e"], w["s"] + 0.02)})
    for corr in P.get("corrections", []):
        t, old, new = corr[:3]
        exact = len(corr) > 3
        cands = [i for i, w in enumerate(out) if ME.clean(w["w"]).lower() == old.lower() and abs(w["s"] - t) < 0.8]
        if not cands:
            print(f"  ! correction not found: {old} @ {t}")
            continue
        i = min(cands, key=lambda k: abs(out[k]["s"] - t))
        tail = "" if exact else out[i]["w"][len(ME.clean(out[i]["w"])):]
        if new:
            out[i]["w"] = new + tail
        elif tail and i > 0:
            out[i - 1]["w"] += tail
            del out[i]
        else:
            del out[i]
    return out


# ------------------------------------------------------------------ camera shots and faces
def shot_at(t):
    for s in TRACK["shots"]:
        if s["start"] <= t < s["end"]:
            return s
    return TRACK["shots"][-1]


def crop_x(shot, t=None):
    """Left edge (source px) of the CROP_W window for this shot at source time t."""
    cx = shot.get("cx", 0.5)
    if t is not None and shot.get("drift"):
        a, b = shot["drift"]
        cx = a + b * t
    return float(min(max(cx * SW - CROP_W / 2, 0), SW - CROP_W))


def add_drift():
    """Shots where the speaker moves: a linear path through 1 s medians of the face position."""
    for s in TRACK["shots"]:
        fs = [f for f in TRACK["faces"] if s["start"] <= f[0] < s["end"]]
        if len(fs) < 12:
            continue
        t = np.array([f[0] for f in fs])
        x = np.array([f[1] for f in fs])
        meds = [(t0 + 0.5, float(np.median(x[(t >= t0) & (t < t0 + 1)]))) for t0 in np.arange(s["start"], s["end"] - 0.5, 1.0)
                if ((t >= t0) & (t < t0 + 1)).sum() >= 3]
        if len(meds) >= 3 and max(m for _, m in meds) - min(m for _, m in meds) > 0.045:
            b, a = np.polyfit([m[0] for m in meds], [m[1] for m in meds], 1)
            s["drift"] = [float(a), float(b)]


add_drift()
DEAD = [(s["start"], s["end"]) for s in TRACK["shots"] if not s.get("n")]   # black frames, end card


def face_out(shot, t):
    """Face centre in the output frame (percent), crop at dx = 0."""
    x0 = crop_x(shot, t)
    fx = ((shot.get("cx", 0.5) * SW - x0) * FW / CROP_W - (FW - W) / 2) / W * 100
    fy = shot.get("cy", 0.4) * 100
    return round(min(max(fx, 20), 80), 1), round(min(max(fy - 3, 22), 60), 1)


# ------------------------------------------------------------------ edits
def snap(ws, a, b):
    """[a, b] (approximate) -> (in, out) on word boundaries, with a little air, never into a dead shot."""
    idx = [i for i, w in enumerate(ws) if w["s"] >= a - 0.03 and w["e"] <= b + 0.03]
    i0, i1 = idx[0], idx[-1]
    first, last = ws[i0], ws[i1]
    t_in = first["s"] - 0.10 if i0 == 0 else max(first["s"] - 0.10, (ws[i0 - 1]["e"] + first["s"]) / 2)
    t_out = last["e"] + 0.15 if i1 + 1 >= len(ws) else min(last["e"] + 0.15, (last["e"] + ws[i1 + 1]["s"]) / 2)
    for d0, d1 in DEAD:
        if d0 < t_out and d1 > t_in:
            if d0 >= first["s"]:
                t_out = min(t_out, d0 - 0.01)
            else:
                t_in = max(t_in, d1 + 0.01)
    return round(t_in, 2), round(t_out, 2), i0, i1


def captions_for(ws, i0, i1, t_in, t_out):
    seg = [dict(w) for w in ws[i0:i1 + 1]]
    c = seg[0]["w"]
    seg[0]["w"] = c[0].upper() + c[1:]
    caps = []
    for ph in ME.phrases(seg):
        for ln in ME.lines(ME.tokens(ph)):
            parts, hl = [], []
            for tok in ln:
                on = any(ME.clean(p["w"]).lower() in ME.KEYWORDS for p in tok["parts"])
                parts += tok["parts"]
                hl += [on] * len(tok["parts"])
            caps.append({"start": round(max(parts[0]["s"], t_in), 2), "end": round(min(parts[-1]["e"] + 0.2, t_out), 2),
                         "words": [{"w": ME.clean(p["w"]), "t": round(max(p["s"], t_in), 2), "hl": h} for p, h in zip(parts, hl)]})
    for a, b in zip(caps, caps[1:]):
        a["end"] = round(min(a["end"], b["start"]), 2)
    return caps


def make_edit(short, ws):
    segs, caps, wide_n = [], [], 0
    passages = []
    for a, b in short["segments"]:
        t_in, t_out, i0, i1 = snap(ws, a, b)
        passages.append((t_in, t_out))
        caps += captions_for(ws, i0, i1, t_in, t_out)
        cuts = [s["start"] for s in TRACK["shots"] if t_in + 0.05 < s["start"] < t_out - 0.05]
        bounds = [t_in] + cuts + [t_out]
        # a long single shot gets one extra cut (a light punch-in) at the sentence end nearest its middle
        ends = [round((w["e"] + ws[k + 1]["s"]) / 2, 2) for k, w in enumerate(ws[i0:i1], i0) if w["w"][-1] in ".?!"]
        for x, y in list(zip(bounds[:-1], bounds[1:])):
            if y - x > 7:
                inside = [t for t in ends if x + 2.5 < t < y - 2.5]
                if inside:
                    bounds.append(min(inside, key=lambda t: abs(t - (x + y) / 2)))
        bounds = sorted(bounds)
        pieces = []
        for x, y in zip(bounds[:-1], bounds[1:]):
            sh = shot_at((x + y) / 2)
            fx, fy = face_out(sh, (x + y) / 2)
            pieces.append({"in": round(x, 2), "out": round(y, 2), "fx": fx, "fy": fy, "wide": sh.get("fh", 0.3) < 0.36})
        close_n = 0
        for p in pieces:
            if p.get("still") is None and not (p["out"] - p["in"] < 0.4 and len(pieces) > 1):
                if p["wide"]:
                    p["zoom"], p["push"] = (1.14, 0.025) if wide_n % 2 == 0 else (1.0, 0.035)
                    wide_n += 1
                else:
                    p["zoom"], p["push"] = (1.0, 0.02) if close_n % 2 == 0 else (1.08, 0.015)
                    close_n += 1
        # A sliver of another camera at a passage edge (the source cuts angles right on a new sentence) would flash:
        # it shows a still of the shot next to it instead, while the sound runs on.
        for k, p in enumerate(pieces):
            if p["out"] - p["in"] < 0.4 and len(pieces) > 1:
                if k == 0:
                    n = pieces[1]
                    p.update(still=round(n["in"] + 1 / FPS, 3), zoom=n["zoom"], push=0, fx=n["fx"], fy=n["fy"])
                elif k == len(pieces) - 1:
                    q = pieces[k - 1]
                    p.update(still=round(q["out"] - 1 / FPS, 3), zoom=round(q["zoom"] * (1 + q["push"]), 4), push=0, fx=q["fx"], fy=q["fy"])
                else:
                    print(f"  ! {short['id']}: short piece {p['in']:.2f}-{p['out']:.2f} inside a passage")
        for p in pieces:
            p.setdefault("zoom", 1.0)
            p.setdefault("push", 0.02)
            seg = {"in": p["in"], "out": p["out"], "zoom": p["zoom"], "push": p["push"], "fx": p["fx"], "fy": p["fy"], "dx": 0}
            if p.get("still") is not None:
                seg["still"] = p["still"]
            segs.append(seg)
    t0 = max(0.0, min(p[0] for p in passages) - 1.0)
    t1 = min(SRC_DUR - 0.05, max(p[1] for p in passages) + 1.0)
    first_len = passages[0][1] - passages[0][0]
    # thumbnail frame: the speaker facing the camera (wide angle), middle of the longest such clip
    front = [s for s in segs if "still" not in s and shot_at((s["in"] + s["out"]) / 2).get("fh", 0.3) < 0.36]
    pool = front or [s for s in segs if "still" not in s] or segs
    pick = max(pool, key=lambda s: s["out"] - s["in"])
    st = {"captions": P.get("caption_style", "surlignage"), "size": P.get("caption_size", 68), "x": 0.5,
          "y": P.get("caption_y", 0.655), "green": BRAND["text_color"], "box": BRAND["box_color"], "maxw": 860}
    return {
        "version": 2, "id": short["id"], "name": short["name"], "title": short["title"],
        "canvas": P["canvas"],
        "footage": {"t0": round(t0, 2), "t1": round(t1, 2), "w": FW, "h": FH},
        "segments": segs,
        "captions": caps,
        "style": st,
        "hook": {"enabled": True, "text": short["hook"], "start": 0.0, "end": round(min(3.4, first_len - 0.1), 2),
                 "x": 0.5, "y": 0.2, "size": 60},
        "logo": {"enabled": True, "x": 0.5, "y": 0.072, "scale": 1.0},
        "thumb": {"text": short["thumb"], "t": round((pick["in"] + pick["out"]) / 2, 2), "blur": 8, "dim": 0.45,
                  "x": 0.5, "y": 0.56, "size": 120},
        "outro": {"enabled": True, "duration": P["outro"]["duration"]},
        "audio": {"xfade": 0.12},
    }


def cmd_edits():
    ws = words()
    (ROOT / "edits").mkdir(exist_ok=True)
    for sh in P["shorts"]:
        e = make_edit(sh, ws)
        json.dump(e, open(ROOT / "edits" / f"{sh['id']}.json", "w"), ensure_ascii=False, indent=1)
        dur = sum(s["out"] - s["in"] for s in e["segments"])
        print(f"{sh['id']}  {dur:5.1f}s + outro  {len(e['segments'])} clips  {len(e['captions'])} lines  "
              f"footage {e['footage']['t0']}-{e['footage']['t1']}  « {sh['name']} »")
        for c in e["captions"]:
            print(f"    {c['start']:7.2f}  " + " ".join(("[" + w["w"] + "]") if w["hl"] else w["w"] for w in c["words"]))


# ------------------------------------------------------------------ footage
def crop_expr(t0, t1):
    """ffmpeg crop x expression over [t0, t1] (t = seconds from t0), piecewise per camera shot."""
    parts = []
    for s in TRACK["shots"]:
        if s["end"] <= t0 or s["start"] >= t1:
            continue
        if s.get("drift"):
            a, b = s["drift"]
            x = f"min(max(({a:.5f}+{b:.6f}*(t+{t0:.3f}))*{SW}-{CROP_W / 2},0),{SW - CROP_W})"
        else:
            x = f"{crop_x(s):.1f}"
        parts.append((s["end"] - t0, x))
    expr = parts[-1][1]
    for end, x in reversed(parts[:-1]):
        expr = f"if(lt(t,{end:.3f}),{x},{expr})"
    return expr


def cmd_footage(ids):
    (ROOT / "assets").mkdir(exist_ok=True)
    (ROOT / "editor" / "media").mkdir(parents=True, exist_ok=True)
    for sh in P["shorts"]:
        if ids and sh["id"] not in ids:
            continue
        e = json.load(open(ROOT / "edits" / f"{sh['id']}.json"))
        t0, t1 = e["footage"]["t0"], e["footage"]["t1"]
        vf = (f"[0:v]crop={CROP_W}:{SH}:x='{crop_expr(t0, t1)}':y=0,scale={FW}:{FH}:flags=lanczos,fps={FPS},"
              f"format=yuv420p,split=2[hq][web]")
        subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-ss", f"{t0:.3f}", "-t", f"{t1 - t0:.3f}", "-i", str(SRC),
                        "-filter_complex", vf,
                        "-map", "[hq]", "-map", "0:a", "-c:v", "libx264", "-preset", "medium", "-crf", "17", "-g", str(FPS),
                        "-c:a", "aac", "-b:a", "256k", "-ar", str(SR), "-movflags", "+faststart", str(ROOT / "assets" / f"{sh['id']}.mp4"),
                        "-map", "[web]", "-map", "0:a", "-c:v", "libx264", "-preset", "slow", "-b:v", "2300k", "-maxrate", "2900k",
                        "-bufsize", "5000k", "-g", str(FPS), "-c:a", "aac", "-b:a", "128k", "-ar", str(SR), "-movflags", "+faststart",
                        str(ROOT / "editor" / "media" / f"{sh['id']}.mp4")], check=True)
        mb = (ROOT / "editor" / "media" / f"{sh['id']}.mp4").stat().st_size / 1e6
        print(f"{sh['id']}: footage {t0}-{t1} ({t1 - t0:.1f}s), editor copy {mb:.1f} MB")


# ------------------------------------------------------------------ composition
def timeline(edit):
    t, clips = 0.0, []
    for i, s in enumerate(edit["segments"]):
        d = round(s["out"] - s["in"], 3)
        clips.append(dict(s, id=f"c{i}", start=round(t, 3), dur=d))
        t += d
    return clips, round(t, 3)


def to_out(clips, src_t):
    for c in clips:
        if c["in"] - 1e-3 <= src_t <= c["out"] + 1e-3:
            return round(c["start"] + src_t - c["in"], 3)
    return None


def captions_out(edit, clips, end):
    out = []
    for g in edit["captions"]:
        s = to_out(clips, g["start"])
        e = to_out(clips, g["end"])
        if s is None:
            continue
        if e is None or e < s:
            c = next(c for c in clips if c["in"] - 1e-3 <= g["start"] <= c["out"] + 1e-3)
            e = c["start"] + c["dur"]
        if e - s < 0.08:
            continue
        words = [{"w": w["w"], "t": max(s, to_out(clips, w["t"]) or s), "hl": bool(w["hl"])} for w in g["words"]]
        out.append({"start": s, "end": min(e, end), "words": words, "x": g.get("x"), "y": g.get("y")})
    out.sort(key=lambda g: g["start"])
    for a, b in zip(out, out[1:]):
        a["end"] = min(a["end"], b["start"])
    return out


def esc(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def rich(text):
    """'a *b* c' -> HTML with the starred words in mint."""
    return re.sub(r"\*([^*]+)\*", r'<span class="em">\1</span>', esc(text))


SYMBOL = ('<svg viewBox="0 0 100 100" width="{s}" height="{s}" fill="none" style="overflow:visible;display:block">'
          '<rect x="20" y="20" width="60" height="60" rx="8" transform="rotate(45 50 50)" stroke="{c}" stroke-width="7.2" '
          'stroke-linecap="round" stroke-dasharray="34.6 21.885" stroke-dashoffset="-4.7"/>'
          '<circle cx="50" cy="50" r="10.6" fill="{c}"/></svg>')
RANGES = {
    "latin-ext": "U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304, U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB, U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF",
    "latin": "U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD",
}


def fonts_css():
    cf = BRAND["caption_font"]
    css = [f'@font-face {{ font-family: "{cf["family"]}"; font-style: normal; font-weight: {w}; '
           f'src: url("assets/fonts/{f}") format("woff2"); unicode-range: {RANGES[r]}; }}' for f, w, r in cf["files"]]
    css += [f'@font-face {{ font-family: "Sora"; font-style: normal; font-weight: 300 700; '
            f'src: url("assets/fonts/Sora-normal-300-700-{r}.woff2") format("woff2"); unicode-range: {RANGES[r]}; }}'
            for r in ("latin-ext", "latin")]
    return "\n".join(css)


# Logo pill and hook box metrics: shared with the editor canvas (editor/shorts.template.html, LOGO / HOOK).
LOGO = {"h": 58, "padL": 12, "sym": 38, "gap": 9, "font": 26, "padR": 22, "bg": "rgba(14,26,23,0.55)"}
HOOK = {"lh": 1.16, "padX": 0.62, "padT": 0.36, "padB": 0.42, "r": 0.34, "bg": "rgba(14,26,23,0.9)", "maxw": 960}


def write_html(edit, clips, end, total, soundtrack):
    st, hk, lg = edit["style"], edit["hook"], edit["logo"]
    t0 = edit["footage"]["t0"]
    margin = (FW - W) / 2
    shots = []
    for c in clips:
        left = round(-margin * (1 + c.get("dx", 0)), 1)
        if c.get("still") is not None:
            media = (f'<img id="{c["id"]}" class="clip" src="assets/stills/{edit["id"]}_{c["id"]}.jpg" alt="" data-start="{c["start"]}" '
                     f'data-duration="{c["dur"]}" data-track-index="0" style="left:{left}px">')
        else:
            media = (f'<video id="{c["id"]}" class="clip" src="assets/{edit["id"]}.mp4" data-start="{c["start"]}" data-duration="{c["dur"]}" '
                     f'data-media-start="{round(c["in"] - t0, 3)}" data-track-index="0" muted playsinline style="left:{left}px"></video>')
        shots.append(f'      <div class="shot" id="w-{c["id"]}" data-layout-allow-overflow><div class="inner" id="i-{c["id"]}" data-layout-allow-overflow>'
                     f'{media}</div></div>')
    caps = captions_out(edit, clips, end)
    cap_html = []
    for i, g in enumerate(caps):
        words = " ".join(f'<span class="w{" hl" if w["hl"] else ""}" data-t="{w["t"]}"><span class="bx"></span><span class="tx">{esc(w["w"])}</span></span>'
                         for w in g["words"])
        gx = st["x"] if g["x"] is None else g["x"]
        gy = st["y"] if g["y"] is None else g["y"]
        cap_html.append(f'      <div class="cap clip" id="cap{i}" data-start="{g["start"]}" data-duration="{round(g["end"] - g["start"], 3)}" '
                        f'data-track-index="2" style="top:{round(gy * H)}px;left:{round((gx - 0.5) * W)}px;right:{round((0.5 - gx) * W)}px">'
                        f'<div class="cap-fit"><div class="cap-line">{words}</div></div></div>')
    hook_html = ""
    if hk["enabled"] and hk["text"].strip():
        lines = "".join(f'<div class="hl-line">{rich(l)}</div>' for l in hk["text"].split("\n"))
        hook_html = (f'      <div id="hook" class="clip" data-layout-allow-overflow data-start="0" data-duration="{round(min(hk["end"] + 0.3, end), 3)}" data-track-index="4" '
                     f'style="left:{round(hk["x"] * W)}px;top:{round(hk["y"] * H)}px;font-size:{hk["size"]}px">'
                     f'<div id="hook-fit"><div id="hook-box">{lines}</div></div></div>')
    logo_html = ""
    if lg["enabled"]:
        s = lg["scale"]
        logo_html = (f'      <div id="logo" data-layout-allow-overflow data-layout-allow-occlusion style="left:{round(lg["x"] * W)}px;top:{round(lg["y"] * H)}px">'
                     f'<div class="pill" style="height:{LOGO["h"] * s}px;padding:0 {LOGO["padR"] * s}px 0 {LOGO["padL"] * s}px;'
                     f'gap:{LOGO["gap"] * s}px;border-radius:{LOGO["h"] * s / 2}px;font-size:{LOGO["font"] * s}px">'
                     f'{SYMBOL.format(s=LOGO["sym"] * s, c=MINT)}<span>LLM Monitor</span></div></div>')
    outro = ""
    if edit["outro"]["enabled"]:
        outro = (f'      <video id="outro" class="clip" src="{P["outro"]["src"]}" data-start="{end}" '
                 f'data-duration="{edit["outro"]["duration"]}" data-track-index="1" muted playsinline></video>')
    variables = json.dumps([{"id": "captionStyle", "type": "enum", "label": "Style des sous-titres", "default": st["captions"],
                             "options": [{"value": k, "label": BRAND["styles"][k][0]} for k in ("ligne", "surlignage", "karaoke")]}],
                           ensure_ascii=False)
    text_css = ("-webkit-text-stroke: 0.09em rgba(14, 26, 23, 0.62); paint-order: stroke fill; "
                "text-shadow: 0 0.04em 0.12em rgba(14, 26, 23, 0.5), 0 0 0.5em rgba(14, 26, 23, 0.35);") if BRAND["outline"] else ""
    data = {"clips": [{k: c[k] for k in ("id", "start", "dur", "zoom", "push", "fx", "fy")} for c in clips], "end": end,
            "fadeWhite": 0.3, "hook": {"on": bool(hook_html), "start": hk["start"], "end": hk["end"]}, "capMax": st.get("maxw", 860)}
    html = f"""<!doctype html>
<html lang="fr" data-composition-variables='{variables}'>
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width={W}, height={H}" />
    <title>{esc(P["title"])} · {esc(edit["name"])}</title>
    <script src="assets/vendor/gsap.min.js"></script>
    <style>
{fonts_css()}
      * {{ margin: 0; padding: 0; box-sizing: border-box; }}
      html, body {{ width: {W}px; height: {H}px; overflow: hidden; background: {INK}; }}
      #root {{ position: relative; width: 100%; height: 100%; overflow: hidden; background: {INK}; font-family: "{BRAND["caption_font"]["family"]}", sans-serif; }}
      .shot {{ position: absolute; inset: 0; overflow: hidden; }}
      .shot .inner {{ position: absolute; inset: 0; }}
      .shot video, .shot img {{ position: absolute; top: 0; width: {FW}px; height: {FH}px; }}
      #outro {{ position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }}
      #whiteout {{ position: absolute; inset: 0; background: #ffffff; opacity: 0; }}
      .cap {{ position: absolute; height: 0; }}
      .cap-fit {{ position: absolute; left: 0; right: 0; top: 0; display: flex; justify-content: center; }}
      .cap-line {{ display: flex; gap: 0 0.1em; align-items: center; transform-origin: 50% 50%; white-space: nowrap;
                  font-weight: {BRAND["caption_font"]["weight"]}; font-size: {st["size"]}px; line-height: 1; letter-spacing: -0.005em; color: #ffffff; margin-top: -0.6em; }}
      .w {{ position: relative; display: inline-block; padding: 0.08em 0.1em 0.12em; }}
      .w .tx {{ position: relative; {text_css} }}
      .w .bx {{ position: absolute; inset: 0; border-radius: 0.18em; background: {st["box"]}; opacity: 0; transform-origin: 0% 50%; }}
      .s-ligne .w.hl .tx, .s-karaoke .w.hl .tx {{ color: {st["green"]}; }}
      .s-surlignage .w.hl .tx {{ -webkit-text-stroke: 0; text-shadow: none; }}
      .s-surlignage .w.hl:has(+ .w.hl) .bx {{ right: -0.1em; border-top-right-radius: 0; border-bottom-right-radius: 0; }}
      .s-surlignage .w.hl + .w.hl .bx {{ border-top-left-radius: 0; border-bottom-left-radius: 0; }}
      .s-karaoke .w .tx {{ -webkit-text-stroke-color: rgba(14, 26, 23, 0.62); }}
      /* Hook title: dark box, Sora 600, starred words in mint (mint stays on dark, as the charter asks). */
      #hook {{ position: absolute; width: 0; height: 0; }}
      #hook-fit {{ position: absolute; left: 0; top: 0; transform: translate(-50%, -50%); }}
      #hook-box {{ font-family: "Sora", sans-serif; font-weight: 600; letter-spacing: -0.01em; color: #ffffff; text-align: center; white-space: nowrap;
                  background: {HOOK["bg"]}; border-radius: {HOOK["r"]}em; padding: {HOOK["padT"]}em {HOOK["padX"]}em {HOOK["padB"]}em; }}
      .hl-line {{ height: {HOOK["lh"]}em; line-height: {HOOK["lh"]}em; }}
      #hook .em, #logo .em {{ color: {MINT}; }}
      #logo {{ position: absolute; width: 0; height: 0; }}
      #logo .pill {{ position: absolute; left: 0; top: 0; transform: translate(-50%, -50%); display: flex; align-items: center; white-space: nowrap;
                    background: {LOGO["bg"]}; color: #ffffff; font-family: "Sora", sans-serif; font-weight: 600; letter-spacing: -0.02em; }}
    </style>
  </head>
  <body>
    <div id="root" data-composition-id="main" data-start="0" data-duration="{total}" data-width="{W}" data-height="{H}" data-fps="{FPS}">
{chr(10).join(shots)}
{chr(10).join(cap_html)}
{hook_html}
{logo_html}
      <div id="whiteout"></div>
{outro}
      <audio id="soundtrack" src="assets/{soundtrack}" data-start="0" data-duration="{total}" data-track-index="3" data-volume="1"></audio>
    </div>
    <script>
      (function () {{
        const E = {json.dumps(data, separators=(",", ":"))};
        const vars = (window.__hyperframes && window.__hyperframes.getVariables) ? window.__hyperframes.getVariables() : {{}};
        const style = vars.captionStyle || "{st["captions"]}";
        document.getElementById("root").classList.add("s-" + style);
        const tl = gsap.timeline({{ paused: true }});

        // Light zooms: each clip holds its framing (around the face) and pushes in slowly.
        E.clips.forEach(function (c) {{
          const inner = document.getElementById("i-" + c.id);
          gsap.set(inner, {{ transformOrigin: c.fx + "% " + c.fy + "%" }});
          tl.fromTo(inner, {{ scale: c.zoom }}, {{ scale: c.zoom * (1 + c.push), duration: c.dur, ease: "none" }}, c.start);
        }});

        // Hook title: pops in, holds, fades out.
        if (E.hook.on) {{
          const box = document.getElementById("hook-box");
          const fit = document.getElementById("hook-fit");
          if (box.offsetWidth > {HOOK["maxw"]}) fit.style.transform = "translate(-50%, -50%) scale(" + ({HOOK["maxw"]} / box.offsetWidth).toFixed(3) + ")";
          if (E.hook.start < 0.05) {{
            // on screen from the very first frame (feeds show it), with a small settle
            tl.set(box, {{ opacity: 1, scale: 0.94 }}, 0);
            tl.to(box, {{ scale: 1, duration: 0.4, ease: "back.out(2)" }}, 0);
          }} else {{
            tl.set(box, {{ opacity: 0, scale: 0.92 }}, 0);
            tl.to(box, {{ opacity: 1, scale: 1, duration: 0.34, ease: "back.out(1.8)" }}, E.hook.start);
          }}
          tl.to(box, {{ opacity: 0, duration: 0.25, ease: "power1.in" }}, E.hook.end);
        }}

        // Captions: fit on one line, soft entrance, style-specific word treatment.
        document.querySelectorAll(".cap").forEach(function (cap) {{
          const line = cap.querySelector(".cap-line");
          const w = line.scrollWidth;
          if (w > E.capMax) cap.querySelector(".cap-fit").style.transform = "scale(" + (E.capMax / w).toFixed(3) + ")";
          const t0 = parseFloat(cap.getAttribute("data-start"));
          const t1 = t0 + parseFloat(cap.getAttribute("data-duration"));
          tl.fromTo(line, {{ opacity: 0, y: 10 }}, {{ opacity: 1, y: 0, duration: 0.14, ease: "power2.out" }}, t0);
          const words = Array.from(cap.querySelectorAll(".w"));
          words.forEach(function (wd, i) {{
            const t = parseFloat(wd.getAttribute("data-t"));
            const bx = wd.querySelector(".bx");
            if (style === "surlignage" && wd.classList.contains("hl")) {{
              tl.fromTo(bx, {{ opacity: 1, scaleX: 0 }}, {{ opacity: 1, scaleX: 1, duration: 0.18, ease: "power3.out" }}, Math.max(t0, t));
            }} else if (style === "karaoke") {{
              const next = i + 1 < words.length ? parseFloat(words[i + 1].getAttribute("data-t")) : t1;
              tl.fromTo(bx, {{ opacity: 0, scale: 0.86 }}, {{ opacity: 1, scale: 1, duration: 0.08, ease: "power2.out" }}, Math.max(t0, t));
              tl.to(bx, {{ opacity: 0, duration: 0.05, ease: "none" }}, Math.max(t0, next) - 0.02);
              if (wd.classList.contains("hl")) {{
                const tx = wd.querySelector(".tx");
                tl.set(tx, {{ color: "#ffffff" }}, Math.max(t0, t));
                tl.set(tx, {{ color: "{st["green"]}" }}, Math.max(t0, next) - 0.02);
              }}
            }}
          }});
        }});

        // Into the outro: a short fade to white (the outro opens on white).
        tl.fromTo("#whiteout", {{ opacity: 0 }}, {{ opacity: 1, duration: E.fadeWhite, ease: "power1.in" }}, E.end - E.fadeWhite);
        tl.set({{}}, {{}}, {total});
        window.__timelines["main"] = tl;
      }})();
    </script>
  </body>
</html>
"""
    (ROOT / "index.html").write_text(html)


# ------------------------------------------------------------------ sound
def load(path):
    x, sr = sf.read(path, dtype="float32", always_2d=True)
    assert sr == SR, (path, sr)
    return np.repeat(x, 2, axis=1) if x.shape[1] == 1 else x


def loudnorm(src, dst, I=-14, TP=-1.0):
    f = f"loudnorm=I={I}:TP={TP}:LRA=11:print_format=json"
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(src), "-af", f, "-f", "null", "-"], capture_output=True, text=True)
    m = json.loads(r.stderr[r.stderr.rfind("{"):r.stderr.rfind("}") + 1])
    f2 = (f"loudnorm=I={I}:TP={TP}:LRA=11:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:"
          f"measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true,aresample={SR}")
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(src), "-af", f2, "-c:a", "pcm_s24le", str(dst)], check=True)


def mix(edit, clips, end, total, out):
    """Voice + the video's own music, clip by clip. Where two passages meet, a short crossfade centred on the cut
    (the source runs on past each edge) keeps the background music from clicking."""
    a = ROOT / "assets"
    tmp = a / f"_src_{edit['id']}.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(a / f"{edit['id']}.mp4"), "-vn", "-ac", "2", "-ar", str(SR),
                    str(tmp)], check=True)
    src = load(tmp)
    t0 = edit["footage"]["t0"]
    n = int(round(total * SR))
    bus = np.zeros((n, 2), np.float32)
    xf = edit["audio"]["xfade"]
    for k, c in enumerate(clips):
        prev_join = k > 0 and abs(clips[k - 1]["out"] - c["in"]) > 0.05
        next_join = k + 1 < len(clips) and abs(clips[k + 1]["in"] - c["out"]) > 0.05
        pre = xf / 2 if prev_join else 0.0
        post = xf / 2 if next_join else 0.0
        s0 = int(round((c["in"] - pre - t0) * SR))
        s1 = int(round((c["out"] + post - t0) * SR))
        seg = src[max(0, s0):s1].copy()
        if len(seg) == 0:
            continue
        L = len(seg)
        env = np.ones(L, np.float32)
        fin = int(xf * SR) if prev_join else (int(0.06 * SR) if k == 0 else 0)
        fout = int(xf * SR) if next_join else 0
        if fin:
            env[:fin] = np.sin(np.linspace(0, np.pi / 2, fin)) ** 2 if prev_join else np.linspace(0, 1, fin)
        if fout:
            env[-fout:] *= np.cos(np.linspace(0, np.pi / 2, fout)) ** 2
        seg *= env[:, None]
        i0 = int(round((c["start"] - pre) * SR))
        j0 = max(0, i0)
        seg = seg[j0 - i0:]
        bus[j0:j0 + len(seg)] += seg[: n - j0]
    i_end = int(end * SR)
    tail = int(0.3 * SR)
    bus[i_end - tail:i_end] *= np.linspace(1, 0, tail)[:, None]
    bus[i_end:] = 0
    if edit["outro"]["enabled"]:
        sfx_tmp = a / "_outro_sfx.wav"
        subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-i", str(ROOT / P["outro"]["src"]), "-vn", "-ac", "2", "-ar", str(SR),
                        str(sfx_tmp)], check=True)
        x = load(sfx_tmp)
        bus[i_end:i_end + len(x)] += x[: n - i_end]
        sfx_tmp.unlink()
    sf.write(a / "_premix.wav", bus, SR, subtype="FLOAT")
    loudnorm(a / "_premix.wav", out)
    for f in (a / "_premix.wav", tmp):
        f.unlink(missing_ok=True)


def stills(edit, clips):
    """Frames held over camera-cut slivers, taken from the render footage."""
    d = ROOT / "assets" / "stills"
    d.mkdir(exist_ok=True)
    for c in clips:
        if c.get("still") is not None:
            subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", "-y", "-ss", f"{c['still'] - edit['footage']['t0']:.3f}",
                            "-i", str(ROOT / "assets" / f"{edit['id']}.mp4"), "-frames:v", "1", "-q:v", "2",
                            str(d / f"{edit['id']}_{c['id']}.jpg")], check=True)


def cmd_build(sid, audio=True):
    edit = json.load(open(ROOT / "edits" / f"{sid}.json"))
    clips, end = timeline(edit)
    stills(edit, clips)
    total = round(end + (edit["outro"]["duration"] if edit["outro"]["enabled"] else 0.0), 3)
    write_html(edit, clips, end, total, f"soundtrack-{sid}.wav")
    if audio:
        mix(edit, clips, end, total, ROOT / "assets" / f"soundtrack-{sid}.wav")
    print(f"{sid}: {len(clips)} clips, {end:.2f}s + outro = {total:.2f}s")
    return total


def cmd_render(ids):
    (ROOT / "renders").mkdir(exist_ok=True)
    for k, sh in enumerate(P["shorts"], 1):
        if ids and sh["id"] not in ids:
            continue
        cmd_build(sh["id"])
        out = ROOT / "renders" / f"{P['slug']}_{k:02d}_{slug(sh['name'])}_9x16.mp4"
        subprocess.run(["npx", "--yes", "hyperframes@0.8.181", "render", "-o", str(out)], check=True, cwd=ROOT)
        print(f"  -> {out.name}")


def cmd_editor():
    """editor/: index.html (shorts.template.html filled in), edits.json, fonts/, media/ (footage made by `footage`, outro)."""
    import shutil
    import make_editor as MK
    ed = ROOT / "editor"
    edits = [json.load(open(ROOT / "edits" / f"{sh['id']}.json")) for sh in P["shorts"]]
    config = {"title": P["title"], "subtitle": P.get("subtitle", ""), "slug": P["slug"], "keywords": P["keywords"],
              "canvas": P["canvas"], "footage": P["footage"], "logo": LOGO, "hook": HOOK,
              "shorts": [{"id": sh["id"], "file": slug(sh["name"])} for sh in P["shorts"]]}
    js = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    brand_js = {"name": BRAND["name"], "font": BRAND["caption_font"]["family"], "weight": BRAND["caption_font"]["weight"],
                "outline": BRAND["outline"], "hlWord": BRAND["hl_word"]}
    sub = {
        "__UI_FONTS_LINK__": BRAND["ui"]["fonts_link"],
        "__PALETTE_CSS__": MK.palette_css(BRAND),
        "__DEMO_CSS__": MK.demo_css(BRAND),
        "__LOGO_SVG__": BRAND["ui"]["logo_svg"],
        "__HL_WORD__": esc(BRAND["hl_word"]),
        "__STYLE_HINT__": esc(BRAND["style_hint"]),
        "__CARD_LIGNE__": esc(BRAND["styles"]["ligne"][1]),
        "__CARD_SURLIGNAGE__": esc(BRAND["styles"]["surlignage"][1]),
        "__CARD_KARAOKE__": esc(BRAND["styles"]["karaoke"][1]),
        "__BOX_COLOR_LABEL__": esc(BRAND["box_color_label"]),
        "__BOX_COLOR_OPTIONS__": MK.options(BRAND["box_colors"]),
        "__TEXT_COLOR_LABEL__": esc(BRAND["text_color_label"]),
        "__TEXT_COLOR_OPTIONS__": MK.options(BRAND["text_colors"]),
        "__OUTRO_LABEL__": f"Outro logo LLM Monitor ({P['outro']['duration']:g} s, fond blanc, effets sonores)".replace(".", ","),
        "__CONFIG_JSON__": js(config),
        "__BRAND_JSON__": js(brand_js),
        "__TITLE__": esc(P["title"]),
        "__SUBTITLE__": esc(P.get("subtitle", "")),
    }
    html = (ed / "shorts.template.html").read_text()
    for k, v in sub.items():
        html = html.replace(k, v)
    left = [k for k in sub if k in html]
    assert not left, left
    (ed / "index.html").write_text(html)
    (ed / "edits.json").write_text("[\n" + ",\n".join(json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in edits) + "\n]\n")
    (ed / "fonts").mkdir(exist_ok=True)
    for f in ("InstrumentSans-normal-400-700-latin-ext.woff2", "InstrumentSans-normal-400-700-latin.woff2",
              "Sora-normal-300-700-latin-ext.woff2", "Sora-normal-300-700-latin.woff2"):
        shutil.copyfile(ROOT / "assets" / "fonts" / f, ed / "fonts" / f)
    (ed / "media").mkdir(exist_ok=True)
    shutil.copyfile(ROOT / P["outro"]["src"], ed / "media" / "outro.mp4")
    missing = [sh["id"] for sh in P["shorts"] if not (ed / "media" / f"{sh['id']}.mp4").exists()]
    print("editor/index.html written" + (f"; footage still missing for {missing}" if missing else ""))


def slug(t):
    import unicodedata
    t = unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", t).strip("-")


if __name__ == "__main__":
    cmd, args = sys.argv[1], sys.argv[2:]
    if cmd == "edits":
        cmd_edits()
    elif cmd == "footage":
        cmd_footage(args)
    elif cmd == "build":
        cmd_build(args[0], audio="--no-audio" not in args)
    elif cmd == "render":
        cmd_render(args)
    elif cmd == "editor":
        cmd_editor()
    else:
        raise SystemExit(__doc__)
