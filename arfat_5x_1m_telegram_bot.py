#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ARAFAT 5X OWNER — WinGo 1M signal + Telegram auto-post
Logic ported from ARAFAT_5X_OWNER_1M_POST.html

Install:
  pip install requests pillow flask

Run:
  python arfat_5x_1m_telegram_bot.py
"""

from __future__ import annotations

import io
import json
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests
from flask import Flask, jsonify
import threading
import os

# =============================================================================
# CONFIG — edit these only
# =============================================================================

TELEGRAM_BOT_TOKEN = "9224776341:AAElJCtXlu8wR7lNZE0yCRPC6-fL4aLlJzU"
TELEGRAM_CHAT_ID = "-1003976859499"

# WinGo 1 Minute history API
WINGO_1M_API = (
    "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
)

# How often to poll (seconds). 1M game → ~15–20s is fine
POLL_INTERVAL_SEC = 15

# Brand text on posts
BRAND_NAME = "𝗔𝗥𝗔𝗙𝗔𝗧➤𝟱𝗫™ 𝗢𝗪𝗡𝗘𝗥"
GAME_LABEL = "WINGO 1M  ·  PREDICTION HISTORY"

# Max history rows kept / drawn on image
MAX_LOG_ROWS = 10

# Request timeout
HTTP_TIMEOUT = 12

# =============================================================================
# Engine state
# =============================================================================

last_sigs: List[str] = []
mode = "MAIN"  # MAIN | LAST
loss_run = 0
last_period: str = ""
plog: List[Dict[str, Any]] = []  # posted / pending signals


def side_of(n: int) -> str:
    return "BIG" if n >= 5 else "SMALL"


def opp(s: str) -> str:
    return "SMALL" if s == "BIG" else "BIG"


def analyse(nums: List[int]) -> Dict[str, str]:
    """
    Port of HTML analyse():
      1. TREND LOCK   : 3+ same side in a row → follow that side
      2. TREND RESUME : 4+ run cut by one opposite → resume old trend
      3. ZIGZAG       : 3+ alternations → opposite of last
      4. else         : EWMA + 10-round balance; avoid 3 identical signals in a row
    """
    global last_sigs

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
    bigs = sum(b[:m10])
    score = (ew - 0.5) * 2 - ((bigs / m10) - 0.5) * 2 * 0.8
    if st == 2:
        score += 0.9 if h[0] == "BIG" else -0.9

    if abs(score) < 0.15:
        sig = random.choice(["BIG", "SMALL"])
    else:
        sig = "BIG" if score > 0 else "SMALL"

    if len(last_sigs) >= 2 and last_sigs[-1] == sig and last_sigs[-2] == sig:
        sig = opp(sig)
    if st >= 3 and sig != h[0]:
        sig = h[0]

    return {"sig": sig, "tag": "AI ANALYSIS"}


def pick_pair(sig: str, nums: List[int]) -> List[int]:
    """Two numbers from the OPPOSITE side, weighted by recent frequency."""
    pool = [0, 1, 2, 3, 4] if sig == "BIG" else [5, 6, 7, 8, 9]
    w = {n: random.random() * 0.001 for n in pool}
    wt = 1.0
    for i in range(min(20, len(nums))):
        if nums[i] in w:
            w[nums[i]] += wt
        wt *= 0.9
    ranked = sorted(pool, key=lambda n: w[n], reverse=True)
    a, b = ranked[0], ranked[1] if len(ranked) > 1 else ranked[0]
    if a == b and len(ranked) > 1:
        b = ranked[1]
    return [a, b]


def status(entry: Dict[str, Any], actual: int) -> str:
    nums = entry.get("nums") or []
    if actual in nums:
        return "JACKPOT"
    if side_of(actual) == entry.get("sig"):
        return "WIN"
    return "LOSS"


def after_size(win: bool) -> None:
    global mode, loss_run
    if mode == "LAST":
        if win:
            mode = "MAIN"
            loss_run = 0
        return
    if win:
        loss_run = 0
        return
    loss_run += 1
    if loss_run >= 2:
        mode = "LAST"
        loss_run = 0


# =============================================================================
# API fetch
# =============================================================================

def fetch_history() -> Optional[List[Dict[str, Any]]]:
    url = f"{WINGO_1M_API}?ts={int(time.time() * 1000)}"
    proxies = [
        url,
        "https://corsproxy.io/?url=" + requests.utils.quote(url, safe=""),
        "https://api.allorigins.win/raw?url=" + requests.utils.quote(url, safe=""),
    ]
    for u in proxies:
        try:
            r = requests.get(u, timeout=HTTP_TIMEOUT, headers={"User-Agent": "Mozilla/5.0"})
            if not r.ok:
                continue
            data = r.json()
            lst = (data.get("data") or {}).get("list") if isinstance(data, dict) else None
            if not lst and isinstance(data, dict):
                lst = data.get("list")
            if lst and len(lst):
                return lst
        except Exception:
            continue
    return None


# =============================================================================
# Telegram
# =============================================================================

def tg_api(method: str, files=None, data=None, json_body=None) -> Dict[str, Any]:
    if not TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN.startswith("YOUR_"):
        raise RuntimeError("Set TELEGRAM_BOT_TOKEN in config")
    api = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    if files:
        r = requests.post(api, data=data or {}, files=files, timeout=HTTP_TIMEOUT)
    else:
        r = requests.post(api, json=json_body or data, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


def tg_send_text(text: str) -> Dict[str, Any]:
    j = tg_api(
        "sendMessage",
        json_body={"chat_id": TELEGRAM_CHAT_ID, "text": text},
    )
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "sendMessage failed")
    return j


def tg_send_photo(png_bytes: bytes, caption: str) -> Dict[str, Any]:
    j = tg_api(
        "sendPhoto",
        data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption[:1024]},
        files={"photo": ("signal.png", png_bytes, "image/png")},
    )
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "sendPhoto failed")
    return j


# =============================================================================
# History image (Pillow) — same layout idea as HTML drawPage
# =============================================================================

def draw_page_png(rows: List[Dict[str, Any]]) -> bytes:
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        raise RuntimeError("Install pillow: pip install pillow")

    rows = rows[:MAX_LOG_ROWS]
    W = 720
    RH = 50
    HY = 292
    R0 = 306
    H = R0 + max(len(rows), 1) * RH + 150

    img = Image.new("RGB", (W, H), (234, 255, 242))
    d = ImageDraw.Draw(img)

    def font(size: int, bold: bool = True):
        # system fallbacks
        candidates = [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ]
        for path in candidates:
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    f_title = font(28)
    f_sub = font(14)
    f_big = font(54)
    f_head = font(13)
    f_row = font(16)
    f_small = font(12)

    # card
    d.rounded_rectangle([22, 22, W - 22, H - 22], radius=34, fill=(255, 255, 255), outline=(0, 200, 83), width=3)

    d.text((W / 2, 70), BRAND_NAME, fill=(0, 121, 58), font=f_title, anchor="mm")
    d.text((W / 2, 108), GAME_LABEL, fill=(92, 138, 114), font=f_sub, anchor="mm")

    cur = rows[0] if rows else None
    if cur:
        d.text(
            (W / 2, 145),
            f"NEXT PERIOD  {cur.get('p', '')}",
            fill=(92, 138, 114),
            font=f_sub,
            anchor="mm",
        )
        sc = (0, 178, 72) if cur.get("sig") == "BIG" else (229, 57, 53)
        d.text((W / 2 - 40, 210), str(cur.get("sig", "")), fill=sc, font=f_big, anchor="mm")
        nums = cur.get("nums") or []
        for i, n in enumerate(nums[:2]):
            cx = W / 2 + 130 + i * 70
            cy = 204
            if n in (0, 5):
                col = (156, 39, 176)
            elif n % 2:
                col = (0, 168, 68)
            else:
                col = (211, 47, 47)
            d.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], fill=col)
            d.text((cx, cy), str(n), fill=(255, 255, 255), font=f_row, anchor="mm")

    X = [96, 212, 326, 468, 610]
    HD = ["PERIOD", "PRED", "NUM", "ACTUAL", "STATUS"]
    for i, h in enumerate(HD):
        d.text((X[i], HY), h, fill=(0, 121, 58), font=f_head, anchor="mm")
    d.rectangle([50, HY + 12, W - 50, HY + 15], fill=(0, 200, 83))

    STC = {
        "WIN": (0, 168, 68),
        "JACKPOT": (224, 160, 0),
        "LOSS": (229, 57, 53),
        "PENDING": (138, 168, 153),
        "MISSED": (138, 168, 153),
    }

    if not rows:
        d.text((W / 2, R0 + 30), "NO SIGNALS YET", fill=(138, 168, 153), font=f_row, anchor="mm")
    else:
        for i, e in enumerate(rows):
            y = R0 + i * RH
            if i % 2 == 0:
                d.rounded_rectangle([50, y, W - 50, y + RH - 4], radius=12, fill=(232, 250, 240))
            cy = y + RH / 2
            d.text((X[0], cy), str(e.get("p", ""))[-4:], fill=(11, 61, 36), font=f_row, anchor="mm")
            sc = (0, 168, 68) if e.get("sig") == "BIG" else (229, 57, 53)
            d.text((X[1], cy), str(e.get("sig", "")), fill=sc, font=f_row, anchor="mm")
            d.text((X[2], cy), " · ".join(str(x) for x in (e.get("nums") or [])), fill=(11, 61, 36), font=f_row, anchor="mm")
            act = e.get("act")
            if act is None:
                d.text((X[3], cy), "···", fill=(138, 168, 153), font=f_row, anchor="mm")
            else:
                lab = f"{'BIG' if act >= 5 else 'SMALL'} ({act})"
                ac = (0, 168, 68) if act >= 5 else (229, 57, 53)
                d.text((X[3], cy), lab, fill=ac, font=f_row, anchor="mm")
            st = e.get("st", "PENDING")
            label = {
                "JACKPOT": "JACKPOT ★",
                "WIN": "WIN ✓",
                "LOSS": "LOSS ✕",
                "PENDING": "···",
            }.get(st, "—")
            d.text((X[4], cy), label, fill=STC.get(st, (138, 168, 153)), font=f_row, anchor="mm")

    # totals
    w = sum(1 for e in plog if e.get("st") == "WIN")
    j = sum(1 for e in plog if e.get("st") == "JACKPOT")
    l = sum(1 for e in plog if e.get("st") == "LOSS")
    fy = H - 118
    bw, gap = 170, 18
    bx = (W - (bw * 3 + gap * 2)) / 2
    for i, (name, val, col) in enumerate(
        [("WIN", w, (0, 168, 68)), ("JACKPOT", j, (224, 160, 0)), ("LOSS", l, (229, 57, 53))]
    ):
        x = bx + i * (bw + gap)
        d.rounded_rectangle([x, fy, x + bw, fy + 70], radius=18, fill=(255, 255, 255))
        d.text((x + bw / 2, fy + 28), str(val), fill=col, font=f_big, anchor="mm")
        d.text((x + bw / 2, fy + 55), name, fill=(92, 138, 114), font=f_small, anchor="mm")

    d.text(
        (W / 2, H - 34),
        "AUTO POST  ·  " + datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
        fill=(138, 168, 153),
        font=f_small,
        anchor="mm",
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def send_page(en: Dict[str, Any]) -> None:
    w = sum(1 for e in plog if e.get("st") == "WIN")
    j = sum(1 for e in plog if e.get("st") == "JACKPOT")
    l = sum(1 for e in plog if e.get("st") == "LOSS")
    cap = "\n".join(
        [
            BRAND_NAME,
            f"PERIOD: {en.get('p')}",
            f"SIGNAL: {en.get('sig')}",
            f"NUMBERS: {' · '.join(str(x) for x in (en.get('nums') or []))}",
            f"WIN {w} | JACKPOT {j} | LOSS {l}",
        ]
    )
    try:
        png = draw_page_png(plog)
        tg_send_photo(png, cap)
        en["sent"] = True
        en["err"] = ""
        print(f"[TG] photo OK period={en.get('p')} {en.get('sig')}")
    except Exception as e:
        try:
            tg_send_text(cap)
            en["sent"] = True
            en["err"] = f"photo failed, text ok: {e}"
            print(f"[TG] text fallback OK period={en.get('p')}")
        except Exception as e2:
            en["sent"] = False
            en["err"] = str(e2)[:120]
            print(f"[TG] FAIL {e2}")


# =============================================================================
# Main loop
# =============================================================================

def resolve_pending(list_data: List[Dict[str, Any]], cur_p: str) -> None:
    changed = False
    for e in plog:
        if e.get("st") != "PENDING":
            continue
        hit = None
        for row in list_data:
            issue = str(row.get("issueNumber") or row.get("issue") or "")
            if issue == str(e.get("p")):
                hit = int(row.get("number") or 0)
                break
        if hit is None:
            try:
                if int(cur_p) > int(str(e.get("p"))):
                    e["st"] = "MISSED"
                    changed = True
            except Exception:
                pass
            continue
        e["act"] = hit
        e["st"] = status(e, hit)
        after_size(side_of(hit) == e.get("sig"))
        changed = True
        print(f"[RESULT] p={e['p']} pred={e['sig']} act={hit} → {e['st']}")
    if changed:
        # optional: re-post update as text
        pass


def auto_post_new(period: str, sig: str, nums: List[int], tag: str) -> None:
    if any(x.get("p") == period for x in plog):
        return
    en = {
        "p": period,
        "sig": sig,
        "nums": nums,
        "act": None,
        "st": "PENDING",
        "t": int(time.time() * 1000),
        "sent": None,
        "err": "",
        "tag": tag,
    }
    plog.insert(0, en)
    del plog[200:]  # cap memory
    last_sigs.append(sig)
    if len(last_sigs) > 6:
        del last_sigs[0]
    print(f"[SIGNAL] period={period} sig={sig} nums={nums} tag={tag}")
    send_page(en)


def sync_once() -> None:
    global last_period
    list_data = fetch_history()
    if not list_data:
        print("[SYNC] offline / no data")
        return

    cur_p = str(list_data[0].get("issueNumber") or list_data[0].get("issue") or "")
    nums = [int(i.get("number") or 0) for i in list_data]

    resolve_pending(list_data, cur_p)

    if cur_p == last_period:
        return
    last_period = cur_p

    try:
        next_p = str(int(cur_p) + 1)
    except Exception:
        next_p = cur_p + "+1"

    result = analyse(nums)
    sig = result["sig"]
    # optional LAST mode flip from HTML afterSize logic is applied on resolve
    pair = pick_pair(sig, nums)
    auto_post_new(next_p, sig, pair, result["tag"])


# =============================================================================
# Flask health server (Render / uptime probes)
# =============================================================================

app = Flask(__name__)


@app.route("/")
@app.route("/health")
@app.route("/healthz")
def health():
    """Render health check — always 200 while process is alive."""
    return jsonify({
        "status": "ok",
        "service": "ARAFAT 5X 1M Telegram Bot",
        "brand": BRAND_NAME,
    }), 200


def run_flask():
    port = int(os.environ.get("PORT", "10000"))
    # 0.0.0.0 required on Render
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)



def main() -> None:
    print("=" * 50)
    print(BRAND_NAME)
    print("WinGo 1M → Telegram auto-post + Flask health")
    print("=" * 50)

    # Start Flask on a background thread (keeps Render healthy)
    flask_thread = threading.Thread(target=run_flask, name="flask-health", daemon=True)
    flask_thread.start()
    print(f"[FLASK] health server on 0.0.0.0:{os.environ.get('PORT', '10000')}")

    if TELEGRAM_BOT_TOKEN.startswith("YOUR_") or str(TELEGRAM_CHAT_ID).startswith("YOUR_"):
        print("ERROR: Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID at top of script.")
        # Keep Flask alive even if token missing
        while True:
            time.sleep(3600)
        return

    try:
        tg_send_text(f"✅ BOT ONLINE — {BRAND_NAME}\nWinGo 1M auto-post started.")
        print("[TG] startup message sent")
    except Exception as e:
        print(f"[TG] startup warning: {e}")

    while True:
        try:
            sync_once()
        except Exception as e:
            print(f"[LOOP] error: {e}")
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
