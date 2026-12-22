#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
𝗔𝗥𝗔𝗙𝗔𝗧➤𝟱𝗫™ 𝗢𝗪𝗡𝗘𝗥  —  WinGo 1M signal bot (Telegram auto-post)

What it does
  * Reads the WinGo 1M history, makes a BIG/SMALL signal + 2 numbers every new period
  * Posts a 3D history-page PHOTO (max 10 rows) + caption + command buttons to your channel
  * START / STOP / STATUS / HISTORY buttons under every post (and a button keyboard in the bot's private chat)
  * Keeps posting every new period until you press STOP (state is saved, survives restarts)
  * Optional Firebase backup of the state/log  (so a Render restart keeps ON/OFF + history)

Install :  pip install -r requirements.txt
Run     :  python arafat_5x_1m_telegram_bot.py
Preview :  python arafat_5x_1m_telegram_bot.py --demo      (writes demo.png, nothing is sent)

First-time setup
  1. Add the bot to the channel as ADMIN with "Post messages".
  2. Open the bot in a PRIVATE chat and send /start  -> you become the owner (only the owner can use the buttons).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import random
import sys
import tempfile
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests
from flask import Flask, jsonify

# =============================================================================
# CONFIG   (environment variables win over the values written here)
# =============================================================================

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or "9224776341:AAElJCtXlu8wR7lNZE0yCRPC6-fL4aLlJzU"
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID") or "-1003976859499"

# secret for the browser relay (wingo_relay.html). Set RELAY_KEY on the server, or use the generated one (/relay shows it)
RELAY_KEY = os.environ.get("RELAY_KEY") or hashlib.sha256(TELEGRAM_BOT_TOKEN.encode()).hexdigest()[:10]

# optional: Telegram user ids allowed to press START/STOP (comma separated). Empty = first /start in private chat.
OWNER_IDS_ENV = os.environ.get("OWNER_IDS", "")

WINGO_1M_API = "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
FIREBASE_URL = os.environ.get("FIREBASE_URL", "https://arafathgnice-default-rtdb.firebaseio.com").rstrip("/")
USE_FIREBASE = os.environ.get("USE_FIREBASE", "1") == "1"
STATE_FILE = os.environ.get("STATE_FILE", "bot_state.json")

DEFAULT_AUTOPOST_ON = True      # first ever start: posting ON (later the saved ON/OFF is respected)
ANNOUNCE_ON_BOOT = True         # send "BOT ONLINE" + buttons to the channel on start
MAX_LOG_ROWS = 10               # rows in every posted history page
KEEP_LOG = 500                  # posts kept in memory/state
HTTP_TIMEOUT = 15

BRAND_NAME = "𝗔𝗥𝗔𝗙𝗔𝗧➤𝟱𝗫™ 𝗢𝗪𝗡𝗘𝗥"
GAME_LABEL = "WINGO 1M  |  PREDICTION HISTORY"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(BASE_DIR, "fonts")
if not os.path.isabs(STATE_FILE):
    STATE_FILE = os.path.join(BASE_DIR, STATE_FILE)


def log(*a: Any) -> None:
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# =============================================================================
# STATE  (one dict, one lock)
# =============================================================================

L = threading.RLock()           # protects S
POST_LOCK = threading.Lock()    # one photo post at a time
S: Dict[str, Any] = {
    "ap_on": DEFAULT_AUTOPOST_ON,
    "owners": [],
    "mode": "MAIN",             # MAIN | LAST
    "loss_run": 0,
    "last_period": "",
    "tg_offset": 0,
    "last_sigs": [],
    "last_pair": "",
    "plog": [],                 # newest first
    "cur": None,                # signal prepared for the next period
}
RUNTIME = {"fetch_fail": 0, "alerted": False, "started": time.time(), "last_api_error": ""}


def _state_payload(limit: int = KEEP_LOG) -> str:
    with L:
        d = {k: v for k, v in S.items() if k != "plog"}
        d["plog"] = S["plog"][:limit]
    return json.dumps(d, ensure_ascii=False)


def _fb_put(payload: str) -> None:
    try:
        r = requests.put(f"{FIREBASE_URL}/py_bot/state.json", data=payload.encode("utf-8"), timeout=8)
        if not r.ok and not RUNTIME.get("fb_warned"):
            RUNTIME["fb_warned"] = True
            log(f"[FIREBASE] write refused (HTTP {r.status_code}) - check database rules; local file still used")
    except Exception as e:
        if not RUNTIME.get("fb_warned"):
            RUNTIME["fb_warned"] = True
            log(f"[FIREBASE] offline: {e}")


def save_state() -> None:
    payload = _state_payload()
    try:
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE_FILE) or ".", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        log(f"[STATE] file save failed: {e}")
    if USE_FIREBASE:
        threading.Thread(target=_fb_put, args=(_state_payload(100),), daemon=True).start()


def load_state() -> None:
    data = None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        log("[STATE] loaded from file")
    except Exception:
        if USE_FIREBASE:
            try:
                r = requests.get(f"{FIREBASE_URL}/py_bot/state.json", timeout=8)
                if r.ok and r.json():
                    data = r.json()
                    log("[STATE] restored from Firebase")
            except Exception:
                pass
    if isinstance(data, dict):
        with L:
            for k in ("ap_on", "owners", "mode", "loss_run", "last_period", "tg_offset", "last_sigs", "last_pair", "plog"):
                if k in data and data[k] is not None:
                    S[k] = data[k]
            for e in S["plog"]:
                if isinstance(e.get("nums"), dict):
                    e["nums"] = list(e["nums"].values())
    for part in OWNER_IDS_ENV.split(","):
        part = part.strip()
        if part.lstrip("-").isdigit() and int(part) not in S["owners"]:
            S["owners"].append(int(part))


# =============================================================================
# SIGNAL ENGINE   (same logic as the HTML file)
# =============================================================================

def side_of(n: int) -> str:
    return "BIG" if n >= 5 else "SMALL"


def opp(s: str) -> str:
    return "SMALL" if s == "BIG" else "BIG"


def analyse(nums: List[int]) -> Dict[str, str]:
    """1 TREND LOCK  2 TREND RESUME  3 ZIGZAG  4 momentum+balance score. A live trend is never reversed."""
    h = [side_of(n) for n in nums]
    n = len(h)
    if n < 4:
        return {"sig": random.choice(["BIG", "SMALL"]), "tag": "WARM UP"}

    st = 1
    for i in range(1, n):
        if h[i] == h[0]:
            st += 1
        else:
            break
    if st >= 3:
        return {"sig": h[0], "tag": f"TREND LOCK x{st}"}

    if st == 1:
        run = 1
        for k in range(2, n):
            if h[k] == h[1]:
                run += 1
            else:
                break
        if run >= 4:
            return {"sig": h[1], "tag": "TREND RESUME"}

    zl = 0
    for j in range(n - 1):
        if h[j] != h[j + 1]:
            zl += 1
        else:
            break
    if zl >= 3:
        return {"sig": opp(h[0]), "tag": f"ZIGZAG x{zl + 1}"}

    b = [1 if x == "BIG" else 0 for x in h]
    ew = 0.5
    for e in range(min(12, n) - 1, -1, -1):
        ew = 0.35 * b[e] + 0.65 * ew
    m10 = min(10, n)
    score = (ew - 0.5) * 2 - ((sum(b[:m10]) / m10) - 0.5) * 2 * 0.8
    if st == 2:
        score += 0.9 if h[0] == "BIG" else -0.9

    sig = random.choice(["BIG", "SMALL"]) if abs(score) < 0.15 else ("BIG" if score > 0 else "SMALL")
    ls = S["last_sigs"]
    if len(ls) >= 2 and ls[-1] == sig and ls[-2] == sig:
        sig = opp(sig)
    if st >= 3 and sig != h[0]:
        sig = h[0]
    return {"sig": sig, "tag": "AI ANALYSIS"}


def pick_pair(sig: str, nums: List[int]) -> List[int]:
    """2 numbers of the OPPOSITE side, taken from the numbers of that side that are trending in the market."""
    pool = [0, 1, 2, 3, 4] if sig == "BIG" else [5, 6, 7, 8, 9]
    w = {n: random.random() * 0.001 for n in pool}
    wt = 1.0
    for i in range(min(20, len(nums))):
        if nums[i] in w:
            w[nums[i]] += wt
        wt *= 0.9
    ranked = sorted(pool, key=lambda x: w[x], reverse=True)
    pair = sorted([ranked[0], ranked[1]])
    key = "-".join(map(str, pair))
    if key == S["last_pair"]:
        pair = sorted([ranked[0], ranked[2]])
        key = "-".join(map(str, pair))
    S["last_pair"] = key
    return pair


def make_signal(nums: List[int]) -> Dict[str, Any]:
    if S["mode"] == "LAST":                       # 2 size-losses in a row -> follow the last market
        sig, tag = side_of(nums[0]), "LAST MARKET"
    else:
        r = analyse(nums)
        sig, tag = r["sig"], r["tag"]
    return {"sig": sig, "nums": pick_pair(sig, nums), "tag": tag}


def status_of(entry: Dict[str, Any], actual: int) -> str:
    if actual in (entry.get("nums") or []):
        return "JACKPOT"
    if side_of(actual) == entry.get("sig"):
        return "WIN"
    return "LOSS"


def after_size(win: bool) -> None:
    """size result only: 2 losses in a row -> LAST market mode; a size win there -> back to the normal logic."""
    if S["mode"] == "LAST":
        if win:
            S["mode"], S["loss_run"] = "MAIN", 0
        return
    if win:
        S["loss_run"] = 0
        return
    S["loss_run"] += 1
    if S["loss_run"] >= 2:
        S["mode"], S["loss_run"] = "LAST", 0


def totals() -> Dict[str, int]:
    with L:
        p = list(S["plog"])
    return {
        "w": sum(1 for e in p if e.get("st") == "WIN"),
        "j": sum(1 for e in p if e.get("st") == "JACKPOT"),
        "l": sum(1 for e in p if e.get("st") == "LOSS"),
        "sent": sum(1 for e in p if e.get("sent") is True),
        "fail": sum(1 for e in p if e.get("sent") is False),
    }


# =============================================================================
# WinGo API
# =============================================================================

UA = ("Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Mobile Safari/537.36")
API_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://draw.ar-lottery01.com/",
    "Origin": "https://draw.ar-lottery01.com",
    "Cache-Control": "no-cache",
}


def _extract_list(data: Any) -> Optional[List[Dict[str, Any]]]:
    if isinstance(data, dict):
        inner = data.get("data")
        lst = inner.get("list") if isinstance(inner, dict) else None
        lst = lst or data.get("list")
        if isinstance(lst, list) and lst:
            return lst
    return None


API_URL = os.environ.get("WINGO_API_URL") or WINGO_1M_API
PLAIN_HEADERS = {"User-Agent": UA, "Accept": "*/*"}
RUNTIME.update({"direct_streak": 0, "relay": None, "source": "-"})


def fetch_direct() -> Any:
    """Ask the WinGo server directly. Returns (list|None, error text with EVERY failure)."""
    url = f"{API_URL}?ts={int(time.time() * 1000)}"
    errs = []
    for label, hdr in (("browser-headers", API_HEADERS), ("plain", PLAIN_HEADERS)):
        try:
            r = requests.get(url, timeout=8, headers=hdr)
            if not r.ok:
                errs.append(f"{label}: HTTP {r.status_code}")
                continue
            lst = _extract_list(r.json())
            if lst:
                return lst, ""
            errs.append(f"{label}: empty/unknown JSON")
        except Exception as e:
            errs.append(f"{label}: {type(e).__name__}")
    return None, "; ".join(errs)


def relay_fresh(max_age: int = 150) -> bool:
    rl = RUNTIME.get("relay")
    return bool(rl) and time.time() - rl["t"] <= max_age


def fetch_history() -> Optional[List[Dict[str, Any]]]:
    # when the server is blocked and the browser relay is alive, do not waste 16 s on every cycle
    skip_direct = RUNTIME["direct_streak"] >= 3 and relay_fresh() and RUNTIME["direct_streak"] % 10 != 0
    err = "skipped (blocked, using relay)"
    if not skip_direct:
        lst, err = fetch_direct()
        if lst:
            RUNTIME.update({"direct_streak": 0, "source": "direct", "last_api_error": ""})
            return lst
    RUNTIME["direct_streak"] += 1
    if relay_fresh():
        RUNTIME["source"] = "relay"
        RUNTIME["last_api_error"] = ""
        return RUNTIME["relay"]["list"]
    RUNTIME["source"] = "-"
    RUNTIME["last_api_error"] = f"direct -> {err} | relay -> " + ("stale" if RUNTIME.get("relay") else "never connected")
    return None


# =============================================================================
# Telegram
# =============================================================================

class TgError(Exception):
    pass


def tg(method: str, data: Optional[dict] = None, files: Optional[dict] = None, timeout: int = HTTP_TIMEOUT) -> Any:
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            r = requests.post(url, data=data or {}, files=files, timeout=timeout)
        else:
            r = requests.post(url, json=data or {}, timeout=timeout)
        j = r.json()
    except Exception as e:
        raise TgError(f"{method}: {type(e).__name__}: {e}")
    if not j.get("ok"):
        raise TgError(f"{method}: {j.get('error_code')} {j.get('description')}")
    return j.get("result")


def inline_kb() -> dict:
    return {"inline_keyboard": [
        [{"text": "▶ START", "callback_data": "ap_on"}, {"text": "■ STOP", "callback_data": "ap_off"}],
        [{"text": "📊 STATUS", "callback_data": "status"}, {"text": "🧾 HISTORY", "callback_data": "hist"}],
    ]}


REPLY_KB = {"keyboard": [[{"text": "▶ START"}, {"text": "■ STOP"}], [{"text": "📊 STATUS"}, {"text": "🧾 HISTORY"}]],
            "resize_keyboard": True, "is_persistent": True}


def send_text(text: str, chat_id: Optional[str] = None, markup: Optional[dict] = None) -> Any:
    d: Dict[str, Any] = {"chat_id": chat_id or TELEGRAM_CHAT_ID, "text": text}
    if markup:
        d["reply_markup"] = markup
    return tg("sendMessage", d)


def send_photo(png: bytes, caption: str, chat_id: Optional[str] = None, markup: Optional[dict] = None) -> Any:
    d: Dict[str, Any] = {"chat_id": chat_id or TELEGRAM_CHAT_ID, "caption": caption[:1024]}
    if markup:
        d["reply_markup"] = json.dumps(markup)
    return tg("sendPhoto", d, files={"photo": ("signal.png", png, "image/png")}, timeout=30)


# =============================================================================
# IMAGE  (3D smooth history page, rendered 2x and scaled down = anti-aliased)
# =============================================================================

from PIL import Image, ImageDraw, ImageFilter, ImageFont   # noqa: E402

SS = 2  # supersampling


def sc(v: float) -> int:
    return int(round(v * SS))


FONT_URLS = {
    "Orbitron.ttf": "https://github.com/google/fonts/raw/main/ofl/orbitron/Orbitron%5Bwght%5D.ttf",
    "Poppins-Bold.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-Bold.ttf",
    "Poppins-SemiBold.ttf": "https://github.com/google/fonts/raw/main/ofl/poppins/Poppins-SemiBold.ttf",
}


def ensure_fonts() -> None:
    os.makedirs(FONT_DIR, exist_ok=True)
    for name, url in FONT_URLS.items():
        path = os.path.join(FONT_DIR, name)
        if os.path.exists(path) and os.path.getsize(path) > 10000:
            continue
        try:
            r = requests.get(url, timeout=25)
            if r.ok and len(r.content) > 10000:
                with open(path, "wb") as f:
                    f.write(r.content)
                log(f"[FONT] downloaded {name}")
        except Exception as e:
            log(f"[FONT] could not download {name}: {e}")


_FC: Dict[Any, ImageFont.FreeTypeFont] = {}
_DEJAVU = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]


def _load(paths: List[str], size: int, weight: Optional[int] = None):
    for p in paths:
        try:
            f = ImageFont.truetype(p, size)
            if weight:
                try:
                    f.set_variation_by_axes([weight])
                except Exception:
                    pass
            return f
        except Exception:
            continue
    try:
        return ImageFont.load_default(size)
    except Exception:
        return ImageFont.load_default()


def f_orb(size: float, weight: int = 800):
    key = ("o", size, weight)
    if key not in _FC:
        _FC[key] = _load([os.path.join(FONT_DIR, "Orbitron.ttf")] + _DEJAVU, sc(size), weight)
    return _FC[key]


def f_sans(size: float, semi: bool = False):
    key = ("s", size, semi)
    if key not in _FC:
        first = os.path.join(FONT_DIR, "Poppins-SemiBold.ttf" if semi else "Poppins-Bold.ttf")
        _FC[key] = _load([first] + _DEJAVU, sc(size))
    return _FC[key]


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(len(a)))


def vgrad(size, c1, c2):
    w, h = size
    im = Image.new("RGB", size)
    d = ImageDraw.Draw(im)
    for y in range(h):
        d.line([(0, y), (w, y)], fill=lerp(c1, c2, y / max(1, h - 1)))
    return im


def hgrad(size, stops):
    w, h = size
    im = Image.new("RGB", size)
    d = ImageDraw.Draw(im)
    n = len(stops) - 1
    for x in range(w):
        t = x / max(1, w - 1) * n
        i = min(int(t), n - 1)
        d.line([(x, 0), (x, h)], fill=lerp(stops[i], stops[i + 1], t - i))
    return im


def soft_shadow(base, box, radius, color, blur, dy):
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    x0, y0, x1, y1 = [sc(v) for v in box]
    ImageDraw.Draw(layer).rounded_rectangle([x0, y0 + sc(dy), x1, y1 + sc(dy)], radius=sc(radius), fill=color)
    base.alpha_composite(layer.filter(ImageFilter.GaussianBlur(sc(blur))))


def glow_text(base, xy, text, font, fill, glow, blur=9, strength=200):
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(layer).text(xy, text, font=font, fill=glow + (strength,), anchor="mm")
    base.alpha_composite(layer.filter(ImageFilter.GaussianBlur(sc(blur))))
    ImageDraw.Draw(base).text(xy, text, font=font, fill=fill, anchor="mm")


def star_points(cx, cy, r):
    import math
    pts = []
    for i in range(10):
        a = -math.pi / 2 + i * math.pi / 5
        rr = r if i % 2 == 0 else r * 0.45
        pts.append((cx + rr * math.cos(a), cy + rr * math.sin(a)))
    return pts


def orb(base, cx, cy, r, hi, lo, number):
    cx, cy, r = sc(cx), sc(cy), sc(r)
    sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).ellipse([cx - r * 0.9, cy + r * 0.75, cx + r * 0.9, cy + r * 1.25], fill=(0, 60, 30, 110))
    base.alpha_composite(sh.filter(ImageFilter.GaussianBlur(sc(7))))
    layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    steps = 48
    for k in range(steps + 1):
        t = k / steps
        rad = r * (1 - t * 0.92)
        ox, oy = cx - r * 0.28 * t, cy - r * 0.32 * t
        d.ellipse([ox - rad, oy - rad, ox + rad, oy + rad], fill=lerp(lo, hi, t) + (255,))
    mask = Image.new("L", base.size, 0)
    ImageDraw.Draw(mask).ellipse([cx - r, cy - r, cx + r, cy + r], fill=255)
    layer.putalpha(Image.composite(layer.getchannel("A"), Image.new("L", base.size, 0), mask))
    base.alpha_composite(layer)
    spec = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(spec).ellipse([cx - r * 0.62, cy - r * 0.72, cx - r * 0.05, cy - r * 0.32], fill=(255, 255, 255, 150))
    base.alpha_composite(spec.filter(ImageFilter.GaussianBlur(sc(2.2))))
    ImageDraw.Draw(base).text((cx, cy + sc(1)), str(number), font=f_orb(26, 900), fill=(255, 255, 255), anchor="mm")


def gradient_brand(base, cy):
    """ARAFAT ➤ 5X™ OWNER with a green gradient (arrow drawn, so no missing glyphs)."""
    big, small = f_orb(31, 900), f_orb(11, 800)
    d = ImageDraw.Draw(base)
    parts = [("t", "ARAFAT", big), ("a", None, None), ("t", "5X", big), ("t", "TM", small), ("t", "OWNER", big)]
    gap = sc(10)
    widths = []
    for kind, txt, fnt in parts:
        widths.append(sc(26) if kind == "a" else int(d.textlength(txt, font=fnt)))
    total = sum(widths) + gap * (len(parts) - 1)
    x = (base.size[0] - total) // 2
    mask = Image.new("L", base.size, 0)
    md = ImageDraw.Draw(mask)
    y = sc(cy)
    for (kind, txt, fnt), w in zip(parts, widths):
        if kind == "a":
            md.polygon([(x, y - sc(8)), (x + w - sc(2), y), (x, y + sc(8)), (x + sc(7), y)], fill=255)
        elif txt == "TM":
            md.text((x, y - sc(13)), txt, font=fnt, fill=255, anchor="lm")
        else:
            md.text((x, y), txt, font=fnt, fill=255, anchor="lm")
        x += w + gap
    grad = hgrad(base.size, [(0, 121, 58), (0, 230, 118), (0, 121, 58)]).convert("RGBA")
    sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
    sh.paste((0, 100, 50, 90), (0, sc(3)), mask)
    base.alpha_composite(sh.filter(ImageFilter.GaussianBlur(sc(3))))
    base.paste(grad, (0, 0), mask)


STATUS_STYLE = {
    "WIN": ((218, 247, 230), (0, 150, 60), "WIN"),
    "JACKPOT": ((255, 241, 200), (190, 125, 0), "JACKPOT"),
    "LOSS": ((253, 225, 225), (205, 40, 40), "LOSS"),
}


def render_page(rows: List[Dict[str, Any]], tot: Dict[str, int]) -> bytes:
    rows = rows[:MAX_LOG_ROWS]
    W, RH, HY, R0 = 720, 50, 292, 306
    H = R0 + max(len(rows), 1) * RH + 166

    base = vgrad((sc(W), sc(H)), (234, 255, 242), (196, 241, 216)).convert("RGBA")
    soft_shadow(base, (22, 22, W - 22, H - 22), 34, (0, 140, 70, 85), 16, 10)
    d = ImageDraw.Draw(base)
    d.rounded_rectangle([sc(22), sc(22), sc(W - 22), sc(H - 22)], radius=sc(34), fill=(255, 255, 255), outline=(0, 200, 83), width=sc(3))
    # soft green sheen on the top of the card
    sheen = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(sheen).rounded_rectangle([sc(30), sc(30), sc(W - 30), sc(150)], radius=sc(28), fill=(0, 230, 118, 14))
    base.alpha_composite(sheen.filter(ImageFilter.GaussianBlur(sc(10))))
    d = ImageDraw.Draw(base)

    gradient_brand(base, 82)
    d = ImageDraw.Draw(base)
    d.text((sc(W / 2), sc(118)), GAME_LABEL, font=f_orb(12.5, 700), fill=(92, 138, 114), anchor="mm")

    cur = rows[0] if rows else None
    if cur:
        d.text((sc(W / 2), sc(150)), f"NEXT PERIOD  {cur.get('p', '')}", font=f_orb(12.5, 800), fill=(92, 138, 114), anchor="mm")
        big = cur.get("sig") == "BIG"
        col, glow = ((0, 178, 72), (0, 230, 118)) if big else ((229, 57, 53), (255, 90, 90))
        glow_text(base, (sc(W / 2 - 78), sc(222)), str(cur.get("sig", "")), f_orb(58, 900), col, glow, blur=10)
        for i, n in enumerate((cur.get("nums") or [])[:2]):
            if n in (0, 5):
                hi, lo = (232, 184, 255), (110, 20, 150)
            elif n % 2:
                hi, lo = (150, 255, 190), (0, 150, 60)
            else:
                hi, lo = (255, 165, 165), (190, 30, 30)
            orb(base, W / 2 + 120 + i * 74, 206, 29, hi, lo, n)
        d = ImageDraw.Draw(base)

    X = [96, 212, 326, 468, 610]
    for i, h in enumerate(["PERIOD", "PRED", "NUM", "ACTUAL", "STATUS"]):
        d.text((sc(X[i]), sc(HY)), h, font=f_orb(11.5, 800), fill=(0, 121, 58), anchor="mm")
    d.rounded_rectangle([sc(50), sc(HY + 12), sc(W - 50), sc(HY + 15)], radius=sc(2), fill=(0, 200, 83))

    if not rows:
        d.text((sc(W / 2), sc(R0 + 30)), "NO SIGNALS YET", font=f_sans(15), fill=(138, 168, 153), anchor="mm")
    for i, e in enumerate(rows):
        y = R0 + i * RH
        if i % 2 == 0:
            d.rounded_rectangle([sc(50), sc(y), sc(W - 50), sc(y + RH - 4)], radius=sc(13), fill=(232, 250, 240))
        cy = sc(y + (RH - 4) / 2)
        d.text((sc(X[0]), cy), str(e.get("p", ""))[-4:], font=f_sans(15, True), fill=(11, 61, 36), anchor="mm")
        big = e.get("sig") == "BIG"
        d.text((sc(X[1]), cy), str(e.get("sig", "")), font=f_sans(14), fill=(0, 168, 68) if big else (229, 57, 53), anchor="mm")
        d.text((sc(X[2]), cy), " · ".join(str(x) for x in (e.get("nums") or [])), font=f_sans(15, True), fill=(11, 61, 36), anchor="mm")
        act = e.get("act")
        if act is None:
            for k in (-9, 0, 9):
                d.ellipse([sc(X[3] + k - 2.5), cy - sc(2.5), sc(X[3] + k + 2.5), cy + sc(2.5)], fill=(138, 168, 153))
        else:
            d.text((sc(X[3]), cy), f"{'BIG' if act >= 5 else 'SMALL'} ({act})", font=f_sans(14),
                   fill=(0, 168, 68) if act >= 5 else (229, 57, 53), anchor="mm")
        st = e.get("st", "PENDING")
        if st in STATUS_STYLE:
            bg, fg, label = STATUS_STYLE[st]
            f = f_sans(12.5)
            tw = d.textlength(label, font=f) / SS + (18 if st == "JACKPOT" else 0)
            pw = tw + 26
            d.rounded_rectangle([sc(X[4] - pw / 2), cy - sc(14), sc(X[4] + pw / 2), cy + sc(14)], radius=sc(14), fill=bg)
            tx = X[4] - tw / 2
            if st == "JACKPOT":
                pts = star_points(0, 0, 7)
                d.polygon([(sc(tx + 7 + px), cy + sc(py)) for px, py in pts], fill=fg)
                tx += 18
            d.text((sc(tx), cy), label, font=f, fill=fg, anchor="lm")
        else:
            for k in (-9, 0, 9):
                d.ellipse([sc(X[4] + k - 2.5), cy - sc(2.5), sc(X[4] + k + 2.5), cy + sc(2.5)], fill=(138, 168, 153))

    fy, bw, gap = H - 134, 170, 18
    bx = (W - (bw * 3 + gap * 2)) / 2
    for i, (name, val, col) in enumerate([("WIN", tot["w"], (0, 168, 68)), ("JACKPOT", tot["j"], (224, 160, 0)), ("LOSS", tot["l"], (229, 57, 53))]):
        x = bx + i * (bw + gap)
        soft_shadow(base, (x, fy, x + bw, fy + 70), 18, (0, 120, 60, 70), 7, 5)
        d = ImageDraw.Draw(base)
        d.rounded_rectangle([sc(x), sc(fy), sc(x + bw), sc(fy + 70)], radius=sc(18), fill=(255, 255, 255), outline=(214, 242, 226), width=sc(1.5))
        d.text((sc(x + bw / 2), sc(fy + 30)), str(val), font=f_orb(27, 900), fill=col, anchor="mm")
        d.text((sc(x + bw / 2), sc(fy + 56)), name, font=f_orb(10, 700), fill=(92, 138, 114), anchor="mm")
    d.text((sc(W / 2), sc(H - 34)), "AUTO POST  -  TOTALS COUNTED FROM ALL POSTS  -  " + datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
           font=f_sans(10, True), fill=(138, 168, 153), anchor="mm")

    out = base.convert("RGB").resize((W, H), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# =============================================================================
# POSTING
# =============================================================================

def caption_for(en: Dict[str, Any]) -> str:
    t = totals()
    return "\n".join([
        BRAND_NAME,
        f"PERIOD: {en.get('p')}",
        f"SIGNAL: {en.get('sig')}",
        f"NUMBERS: {' · '.join(str(x) for x in (en.get('nums') or []))}",
        f"WIN {t['w']} | JACKPOT {t['j']} | LOSS {t['l']}",
    ])


def snapshot_rows() -> List[Dict[str, Any]]:
    with L:
        return [dict(e) for e in S["plog"][:MAX_LOG_ROWS]]


def send_page(en: Dict[str, Any]) -> None:
    cap = caption_for(en)
    with POST_LOCK:
        try:
            png = render_page(snapshot_rows(), totals())
            send_photo(png, cap, markup=inline_kb())
            ok, err = True, ""
            log(f"[POST] photo sent  period={en['p']}  {en['sig']}  {en['nums']}")
        except Exception as e1:
            log(f"[POST] photo failed ({e1}); trying text")
            try:
                send_text(cap, markup=inline_kb())
                ok, err = True, f"photo failed: {str(e1)[:80]}"
            except Exception as e2:
                ok, err = False, str(e2)[:120]
                log(f"[POST] FAILED {e2}")
    with L:
        en["sent"], en["err"] = ok, err
    save_state()
    if not ok:
        notify_owners(f"⚠️ POST FAILED for period {en['p']}\n{err}\nCheck: bot is ADMIN in the channel with 'Post messages'.")


def post_current() -> bool:
    """Create the log entry for the prepared signal and post it. Safe to call twice (never double posts)."""
    with L:
        cur = S["cur"]
        if not cur or cur.get("posted"):
            return False
        if any(e.get("p") == cur["p"] for e in S["plog"]):
            cur["posted"] = True
            return False
        en = {"p": cur["p"], "sig": cur["sig"], "nums": cur["nums"], "act": None, "st": "PENDING",
              "t": int(time.time() * 1000), "sent": None, "err": "", "tag": cur["tag"]}
        S["plog"].insert(0, en)
        del S["plog"][KEEP_LOG:]
        S["last_sigs"].append(cur["sig"])
        del S["last_sigs"][:-6]
        cur["posted"] = True
        log(f"[SIGNAL] period={en['p']} {en['sig']} nums={en['nums']} tag={en['tag']}")
    send_page(en)
    return True


def post_history_page(chat_id: Optional[str]) -> None:
    with POST_LOCK:
        png = render_page(snapshot_rows(), totals())
        t = totals()
        send_photo(png, f"{BRAND_NAME}\nHISTORY PAGE\nWIN {t['w']} | JACKPOT {t['j']} | LOSS {t['l']}", chat_id=chat_id, markup=inline_kb())


def notify_owners(text: str) -> None:
    with L:
        owners = list(S["owners"])
    for oid in owners:
        try:
            send_text(text, chat_id=str(oid))
        except Exception:
            pass


# =============================================================================
# SYNC LOOP
# =============================================================================

def resolve_pending(rows: List[Dict[str, Any]], cur_p: str) -> None:
    changed = False
    with L:
        for e in S["plog"]:
            if e.get("st") != "PENDING":
                continue
            hit = None
            for row in rows:
                if str(row.get("issueNumber") or row.get("issue") or "") == str(e["p"]):
                    hit = int(row.get("number") or 0)
                    break
            if hit is None:
                try:
                    if int(cur_p) > int(str(e["p"])):
                        e["st"] = "MISSED"
                        changed = True
                except Exception:
                    pass
                continue
            e["act"], e["st"] = hit, status_of(e, hit)
            after_size(side_of(hit) == e["sig"])
            changed = True
            log(f"[RESULT] p={e['p']} pred={e['sig']} nums={e['nums']} actual={hit} -> {e['st']}  (mode={S['mode']})")
    if changed:
        save_state()


def sync_once() -> bool:
    """True when a NEW period was found."""
    rows = fetch_history()
    if not rows:
        RUNTIME["fetch_fail"] += 1
        log(f"[SYNC] no data ({RUNTIME['last_api_error']})  fails={RUNTIME['fetch_fail']}")
        if RUNTIME["fetch_fail"] >= 6 and not RUNTIME["alerted"]:
            RUNTIME["alerted"] = True
            notify_owners("⚠️ WinGo 1M data is not reaching the bot.\n"
                          f"{RUNTIME['last_api_error']}\n\n"
                          "Send /diag to see exactly what the server gets.\n"
                          "If the server IP is blocked, run the browser relay: send /relay for the steps.")
        return False
    if RUNTIME["alerted"]:
        notify_owners("✅ WinGo 1M data source is back.")
    RUNTIME["fetch_fail"], RUNTIME["alerted"] = 0, False

    cur_p = str(rows[0].get("issueNumber") or rows[0].get("issue") or "")
    nums = [int(i.get("number") or 0) for i in rows]
    resolve_pending(rows, cur_p)

    with L:
        if cur_p == S["last_period"]:
            return False
        S["last_period"] = cur_p
        try:
            next_p = str(int(cur_p) + 1)
        except Exception:
            next_p = cur_p + "+1"
        sig = make_signal(nums)
        S["cur"] = {"p": next_p, **sig, "posted": False}
        posting = S["ap_on"]
    save_state()
    if posting:
        post_current()
    else:
        log(f"[SYNC] new period {next_p}  {sig['sig']}  (posting is OFF)")
    return True


def sync_loop() -> None:
    while True:
        found = False
        try:
            found = sync_once()
        except Exception as e:
            log(f"[SYNC] error: {type(e).__name__}: {e}")
        now = time.time()
        into_minute = now % 60
        if found:
            wait = 60 - into_minute + 1.0                  # next period starts at the next minute boundary
        elif into_minute < 30:
            wait = 2.0                                     # period just rolled: poll fast until it shows up
        else:
            wait = min(20.0, 60 - into_minute + 1.0)
        time.sleep(max(1.0, wait))


# =============================================================================
# COMMANDS / BUTTONS
# =============================================================================

def is_owner(uid: Optional[int]) -> bool:
    with L:
        return uid is not None and uid in S["owners"]


def status_text() -> str:
    t = totals()
    with L:
        on, mode, p = S["ap_on"], S["mode"], S["last_period"]
    return (f"AUTO POST: {'ON ▶' if on else 'OFF ■'}  |  MODE: {mode}\n"
            f"SENT {t['sent']}  FAIL {t['fail']}\n"
            f"WIN {t['w']} | JACKPOT {t['j']} | LOSS {t['l']}\n"
            f"LAST PERIOD ...{p[-4:] if p else '----'}")


def set_autopost(on: bool) -> None:
    with L:
        S["ap_on"] = on
    save_state()
    log(f"[CMD] AUTO POST {'ON' if on else 'OFF'}")
    if on:
        with L:
            cur = S["cur"]
            fresh = bool(cur) and not cur.get("posted") and S["last_period"] and cur["p"] == str(int(S["last_period"]) + 1)
        if fresh:
            threading.Thread(target=post_current, daemon=True).start()


def diag_text() -> str:
    lines = ["🔎 DIAGNOSIS"]
    try:
        lines.append("server IP: " + requests.get("https://api.ipify.org", timeout=6).text.strip())
    except Exception as e:
        lines.append(f"server IP: unknown ({type(e).__name__})")
    url = f"{API_URL}?ts={int(time.time() * 1000)}"
    t0 = time.time()
    try:
        r = requests.get(url, timeout=10, headers=API_HEADERS)
        ms = int((time.time() - t0) * 1000)
        lst = None
        try:
            lst = _extract_list(r.json())
        except Exception:
            pass
        lines.append(f"WinGo API: HTTP {r.status_code} in {ms} ms, {'list OK (' + str(len(lst)) + ' rows)' if lst else 'NO LIST'}")
        if not lst:
            lines.append("body: " + r.text[:140].replace("\n", " "))
    except Exception as e:
        lines.append(f"WinGo API: {type(e).__name__} after {int((time.time() - t0) * 1000)} ms  (server cannot reach it)")
    rl = RUNTIME.get("relay")
    lines.append("browser relay: " + (f"alive, {int(time.time() - rl['t'])}s ago" if rl else "never connected"))
    lines.append(f"data source in use: {RUNTIME['source']}")
    return "\n".join(lines)


def relay_text() -> str:
    base = os.environ.get("RENDER_EXTERNAL_URL") or "https://<your-bot>.onrender.com"
    return ("🌐 BROWSER RELAY\nUse this when the server IP is blocked by the WinGo site.\n\n"
            "1) Open wingo_relay.html on a phone/PC that can open WinGo.\n"
            f"2) Bot URL: {base}\n3) Key: {RELAY_KEY}\n4) Press START and keep the page open.\n\n"
            "The page reads the data in the browser and hands it to the bot.")


def panel_text(prefix: str) -> str:
    return f"{prefix}\n{BRAND_NAME}\n\n{status_text()}"


def handle_text_command(text: str, chat_id: str, uid: Optional[int], chat_type: str, from_channel: bool) -> None:
    t = text.strip()
    low = t.lower()
    cmd = low.split()[0].split("@")[0] if low.startswith("/") else low
    table = {"/start": "on", "▶ start": "on", "/stop": "off", "■ stop": "off", "/status": "status", "📊 status": "status",
             "/history": "hist", "🧾 history": "hist", "/help": "help", "/diag": "diag", "/relay": "relay"}
    action = table.get(cmd) or table.get(low)
    if not action:
        return

    allowed = from_channel and chat_id == str(TELEGRAM_CHAT_ID)         # only admins can write in the channel
    if not allowed:
        with L:
            if not S["owners"] and chat_type == "private" and action == "on" and uid is not None:
                S["owners"].append(uid)                                  # first /start in private = owner
                log(f"[OWNER] registered {uid}")
        allowed = is_owner(uid)
    if not allowed:
        if chat_type == "private":
            send_text("🔒 This is a private control bot.", chat_id=chat_id)
        return
    if uid is not None and chat_type == "private":
        with L:
            if uid not in S["owners"]:
                S["owners"].append(uid)
        save_state()

    markup = REPLY_KB if chat_type == "private" else inline_kb()
    if action == "on":
        set_autopost(True)
        send_text(panel_text("▶ AUTO POST STARTED"), chat_id=chat_id, markup=markup)
    elif action == "off":
        set_autopost(False)
        send_text(panel_text("■ AUTO POST STOPPED"), chat_id=chat_id, markup=markup)
    elif action == "status":
        send_text(panel_text("📊 STATUS"), chat_id=chat_id, markup=markup)
    elif action == "hist":
        post_history_page(chat_id)
    elif action == "diag":
        send_text(diag_text(), chat_id=chat_id, markup=markup)
    elif action == "relay":
        send_text(relay_text(), chat_id=chat_id, markup=markup)
    elif action == "help":
        send_text("/start  start auto post\n/stop  stop auto post\n/status  show status\n/history  history page\n"
                  "/diag  test the data source\n/relay  browser relay info\n\nOr use the buttons.", chat_id=chat_id, markup=markup)


def handle_callback(cq: Dict[str, Any]) -> None:
    cid, data = cq.get("id"), cq.get("data")
    uid = (cq.get("from") or {}).get("id")
    msg = cq.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", TELEGRAM_CHAT_ID))

    def answer(text: str, alert: bool = False) -> None:
        try:
            tg("answerCallbackQuery", {"callback_query_id": cid, "text": text[:200], "show_alert": alert})
        except TgError as e:
            log(f"[CB] answer failed: {e}")

    if data == "status":
        answer(status_text(), alert=True)
        return
    if not is_owner(uid):
        with L:
            none_yet = not S["owners"]
        answer("Send /start to the bot in a PRIVATE chat first to register as owner." if none_yet
               else "Only the owner can use this button.", alert=True)
        return
    if data == "ap_on":
        set_autopost(True)
        answer("▶ AUTO POST ON")
    elif data == "ap_off":
        set_autopost(False)
        answer("■ AUTO POST OFF")
    elif data == "hist":
        answer("Posting history page...")
        try:
            post_history_page(chat_id)
        except Exception as e:
            log(f"[CB] history failed: {e}")


def poll_loop() -> None:
    while True:
        try:
            ups = tg("getUpdates", {"offset": S["tg_offset"], "timeout": 25,
                                    "allowed_updates": ["message", "channel_post", "callback_query"]}, timeout=40)
        except TgError as e:
            log(f"[POLL] {e}")
            time.sleep(5)
            continue
        for u in ups or []:
            with L:
                S["tg_offset"] = max(S["tg_offset"], int(u.get("update_id", 0)) + 1)
            try:
                if "callback_query" in u:
                    handle_callback(u["callback_query"])
                else:
                    m = u.get("message") or u.get("channel_post") or {}
                    txt = m.get("text")
                    if txt:
                        chat = m.get("chat") or {}
                        handle_text_command(txt, str(chat.get("id", "")), (m.get("from") or {}).get("id"),
                                            chat.get("type", ""), "channel_post" in u)
            except Exception as e:
                log(f"[POLL] handler error: {type(e).__name__}: {e}")
        if ups:
            save_state()


# =============================================================================
# FLASK (keeps Render alive:  ping /health every few minutes)
# =============================================================================

app = Flask(__name__)


@app.route("/")
@app.route("/health")
@app.route("/healthz")
def health():
    t = totals()
    with L:
        return jsonify({"status": "ok", "brand": BRAND_NAME, "auto_post": S["ap_on"], "mode": S["mode"],
                        "last_period": S["last_period"], "posts_sent": t["sent"], "posts_failed": t["fail"],
                        "uptime_sec": int(time.time() - RUNTIME["started"]),
                        "data_fetch_fails": RUNTIME["fetch_fail"], "data_source": RUNTIME["source"], "last_api_error": RUNTIME["last_api_error"]}), 200


def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
    return resp


@app.route("/relay", methods=["POST", "OPTIONS"])
def relay():
    from flask import request, make_response
    if request.method == "OPTIONS":
        return _cors(make_response("", 204))
    try:
        body = json.loads(request.get_data(as_text=True) or "{}")
    except Exception:
        return _cors(make_response(jsonify({"ok": False, "error": "bad json"}), 400))
    if body.get("key") != RELAY_KEY:
        return _cors(make_response(jsonify({"ok": False, "error": "wrong key"}), 403))
    lst = body.get("list")
    if not isinstance(lst, list) or len(lst) < 5 or not all(isinstance(x, dict) and "issueNumber" in x and "number" in x for x in lst):
        return _cors(make_response(jsonify({"ok": False, "error": "bad list"}), 400))
    first = RUNTIME.get("relay") is None
    RUNTIME["relay"] = {"t": time.time(), "list": lst}
    if first:
        log("[RELAY] browser relay connected")
    return _cors(jsonify({"ok": True, "rows": len(lst), "latest": lst[0].get("issueNumber")}))


def run_flask() -> None:
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


# =============================================================================
# MAIN
# =============================================================================

def self_check() -> None:
    try:
        me = tg("getMe")
        log(f"[BOT] @{me.get('username')} ok")
    except TgError as e:
        log(f"[BOT] TOKEN PROBLEM: {e}")
        return
    try:
        tg("deleteWebhook", {"drop_pending_updates": False})     # a webhook would block getUpdates (HTTP 409)
    except TgError as e:
        log(f"[BOT] deleteWebhook: {e}")
    try:
        chat = tg("getChat", {"chat_id": TELEGRAM_CHAT_ID})
        mem = tg("getChatMember", {"chat_id": TELEGRAM_CHAT_ID, "user_id": me["id"]})
        okpost = mem.get("status") in ("administrator", "creator") and mem.get("can_post_messages", True)
        log(f"[CHANNEL] {chat.get('title')}  bot status={mem.get('status')}  can_post={okpost}")
        if not okpost:
            log("[CHANNEL] !!! make the bot ADMIN with 'Post messages' - otherwise nothing can be posted")
    except TgError as e:
        log(f"[CHANNEL] cannot read the channel: {e}   (wrong chat id, or the bot was never added)")


def demo() -> None:
    ensure_fonts()
    rows = []
    sample = [("BIG", [1, 3], 7, "WIN"), ("SMALL", [6, 8], 8, "JACKPOT"), ("BIG", [0, 2], 3, "LOSS"), ("SMALL", [5, 9], 2, "WIN"),
              ("BIG", [1, 4], 9, "WIN"), ("SMALL", [7, 8], 6, "LOSS"), ("BIG", [2, 3], 3, "JACKPOT"), ("SMALL", [5, 6], 0, "WIN"),
              ("BIG", [0, 4], 6, "WIN")]
    rows.append({"p": "20261221100123", "sig": "SMALL", "nums": [5, 8], "act": None, "st": "PENDING"})
    for i, (s, n, a, st) in enumerate(sample):
        rows.append({"p": str(20261221100122 - i), "sig": s, "nums": n, "act": a, "st": st})
    png = render_page(rows, {"w": 14, "j": 4, "l": 6, "sent": 24, "fail": 0})
    with open("demo.png", "wb") as f:
        f.write(png)
    print("demo.png written")


def main() -> None:
    if "--demo" in sys.argv:
        demo()
        return
    print("=" * 56)
    print(BRAND_NAME)
    print("WinGo 1M  ·  Telegram auto-post bot")
    print("=" * 56)
    ensure_fonts()
    load_state()
    threading.Thread(target=run_flask, name="flask", daemon=True).start()
    log(f"[FLASK] port {os.environ.get('PORT', '10000')}")

    log(f"[RELAY] key={RELAY_KEY}  endpoint=<this server>/relay")
    self_check()
    if ANNOUNCE_ON_BOOT:
        try:
            send_text(f"🤖 BOT ONLINE\n{BRAND_NAME}\n\n{status_text()}", markup=inline_kb())
        except TgError as e:
            log(f"[BOOT] announce failed: {e}")

    threading.Thread(target=poll_loop, name="poll", daemon=True).start()
    threading.Thread(target=sync_loop, name="sync", daemon=True).start()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
