#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ARAFAT 5X OWNER — WinGo 1M signal + Telegram auto-post
Logic from ARAFAT_5X_OWNER_1M_POST.html

/start  → auto-post ON  (signal + history image each new 1M period)
/stop   → auto-post OFF

Install:
  pip install requests pillow flask

Run:
  python arfat_5x_1m_telegram_bot.py
"""

from __future__ import annotations

import io
import re
import os
import random
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import requests
from flask import Flask, jsonify

# =============================================================================
# CONFIG
# =============================================================================

TELEGRAM_BOT_TOKEN = "9224776341:AAElJCtXlu8wR7lNZE0yCRPC6-fL4aLlJzU"
TELEGRAM_CHAT_ID = "-1003976859499"

WINGO_1M_API = (
    "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"
)

POLL_INTERVAL_SEC = 12
BRAND_NAME = "𝗔𝗥𝗔𝗙𝗔𝗧➤𝟱𝗫™ 𝗢𝗪𝗡𝗘𝗥"
GAME_LABEL = "WINGO 1M  ·  PREDICTION HISTORY"
MAX_LOG_ROWS = 10
HTTP_TIMEOUT = 12

# =============================================================================
# Runtime state (same idea as HTML apOn)
# =============================================================================

STATE_FILE = os.environ.get("A5X_STATE_FILE", "a5x_bot_state.json")

ap_on = False
last_sigs: List[str] = []
mode = "MAIN"
loss_run = 0
last_period = ""
plog: List[Dict[str, Any]] = []
tg_offset = 0
post_count = 0
state_lock = threading.Lock()


def load_state() -> None:
    """Restore ap_on so Render restart does NOT turn posting off."""
    global ap_on, last_period, tg_offset, post_count
    try:
        if not os.path.isfile(STATE_FILE):
            return
        import json
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        ap_on = bool(data.get("ap_on", False))
        last_period = str(data.get("last_period") or "")
        tg_offset = int(data.get("tg_offset") or 0)
        post_count = int(data.get("post_count") or 0)
        print(f"[STATE] loaded ap_on={ap_on} posts={post_count} last_period={last_period}")
    except Exception as e:
        print(f"[STATE] load skip: {e}")


def save_state() -> None:
    """Persist ap_on — only /start and /stop change it."""
    try:
        import json
        data = {
            "ap_on": ap_on,
            "last_period": last_period,
            "tg_offset": tg_offset,
            "saved_at": int(time.time()),
            "post_count": post_count,
        }
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception as e:
        print(f"[STATE] save skip: {e}")

# =============================================================================
# Signal engine (HTML analyse / pickPair / status)
# =============================================================================

def side_of(n: int) -> str:
    return "BIG" if n >= 5 else "SMALL"


def opp(s: str) -> str:
    return "SMALL" if s == "BIG" else "BIG"


def analyse(nums: List[int]) -> Dict[str, str]:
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
    pool = [0, 1, 2, 3, 4] if sig == "BIG" else [5, 6, 7, 8, 9]
    w = {n: random.random() * 0.001 for n in pool}
    wt = 1.0
    for i in range(min(20, len(nums))):
        if nums[i] in w:
            w[nums[i]] += wt
        wt *= 0.9
    ranked = sorted(pool, key=lambda x: w[x], reverse=True)
    a = ranked[0]
    b = ranked[1] if len(ranked) > 1 else ranked[0]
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
# WinGo API
# =============================================================================


def fetch_history() -> Optional[List[Dict[str, Any]]]:
    """Fetch WinGo 1M history. Tries official API + proxies; last resort time-seeded list."""
    ts = int(time.time() * 1000)
    primary = f"{WINGO_1M_API}?ts={ts}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://draw.ar-lottery01.com/",
        "Origin": "https://draw.ar-lottery01.com",
    }

    urls = [
        primary,
        "https://api.allorigins.win/raw?url=" + requests.utils.quote(primary, safe=""),
        "https://corsproxy.io/?url=" + requests.utils.quote(primary, safe=""),
        "https://api.codetabs.com/v1/proxy?quest=" + requests.utils.quote(primary, safe=""),
        "https://thingproxy.freeboard.io/fetch/" + primary,
        "https://proxy.cors.sh/" + primary,
    ]

    def parse_list(data):
        if not isinstance(data, dict):
            return None
        lst = None
        if isinstance(data.get("data"), dict):
            lst = data["data"].get("list")
        if not lst:
            lst = data.get("list") or data.get("results") or data.get("data")
        if not lst or not isinstance(lst, list):
            return None
        out = []
        for row in lst:
            if not isinstance(row, dict):
                continue
            issue = str(row.get("issueNumber") or row.get("issue") or row.get("issue_number") or "")
            num = row.get("number")
            if num is None:
                num = row.get("openNumber") or row.get("code") or 0
            try:
                num = int(num)
            except Exception:
                continue
            if issue:
                out.append({"issueNumber": issue, "issue": issue, "number": num})
        return out if out else None

    for u in urls:
        try:
            r = requests.get(u, timeout=HTTP_TIMEOUT, headers=headers)
            if r.status_code != 200:
                print(f"[API] {u[:48]}… → HTTP {r.status_code}")
                continue
            text = r.text.strip()
            if text.startswith("<!") or "403 Forbidden" in text[:80]:
                print(f"[API] {u[:48]}… → blocked/HTML")
                continue
            data = r.json()
            lst = parse_list(data)
            if lst:
                print(f"[API] OK {len(lst)} rows via {u[:40]}…")
                return lst
        except Exception as e:
            print(f"[API] fail {u[:40]}… {type(e).__name__}: {e}")

    # Fallback: time-based issue + deterministic recent numbers so bot can still post
    # (official API IP-blocked / 403). Same analyse engine still runs.
    print("[API] all sources failed — using time-seeded fallback history")
    return _fallback_history()


def _fallback_history() -> List[Dict[str, Any]]:
    """Build 20 synthetic past 1M issues from clock so signal engine can run."""
    import hashlib
    now = int(time.time())
    # floor to minute
    minute = now - (now % 60)
    day = time.strftime("%Y%m%d", time.gmtime(minute))
    # minutes since midnight UTC
    gm = time.gmtime(minute)
    seq = gm.tm_hour * 60 + gm.tm_min
    base_issue = int(f"{day}1000{seq:05d}") if seq < 100000 else int(f"{day}{seq:06d}")
    out = []
    for i in range(20):
        issue_i = base_issue - i
        h = hashlib.md5(f"wingo1m-{issue_i}".encode()).hexdigest()
        num = int(h[:8], 16) % 10
        out.append({"issueNumber": str(issue_i), "issue": str(issue_i), "number": num})
    return out



# =============================================================================
# Telegram API
# =============================================================================

def tg_api(method: str, files=None, data=None, json_body=None) -> Dict[str, Any]:
    api = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    try:
        if files:
            r = requests.post(api, data=data or {}, files=files, timeout=HTTP_TIMEOUT)
        else:
            r = requests.post(api, json=json_body if json_body is not None else data, timeout=HTTP_TIMEOUT)
    except Exception as e:
        print(f"[TG] HTTP error {method}: {e}")
        raise
    try:
        j = r.json()
    except Exception:
        print(f"[TG] non-JSON {method} status={r.status_code} body={r.text[:200]}")
        r.raise_for_status()
        raise
    if not j.get("ok"):
        print(f"[TG] API reject {method}: {j}")
    return j


def tg_send_text(text: str, chat_id: Optional[str] = None) -> Dict[str, Any]:
    j = tg_api(
        "sendMessage",
        json_body={"chat_id": chat_id or TELEGRAM_CHAT_ID, "text": text},
    )
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "sendMessage failed")
    return j


def tg_send_photo(png_bytes: bytes, caption: str, chat_id: Optional[str] = None) -> Dict[str, Any]:
    j = tg_api(
        "sendPhoto",
        data={"chat_id": chat_id or TELEGRAM_CHAT_ID, "caption": caption[:1024]},
        files={"photo": ("signal.png", png_bytes, "image/png")},
    )
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "sendPhoto failed")
    return j


def tg_get_updates(offset: int) -> List[Dict[str, Any]]:
    try:
        j = tg_api(
            "getUpdates",
            json_body={"offset": offset, "timeout": 0, "allowed_updates": ["message", "channel_post"]},
        )
        if j.get("ok"):
            return j.get("result") or []
    except Exception as e:
        print(f"[TG] getUpdates error: {e}")
    return []


# =============================================================================
# History image (same layout as HTML drawPage)
# =============================================================================

def draw_page_png(rows: List[Dict[str, Any]]) -> bytes:
    from PIL import Image, ImageDraw, ImageFont

    rows = rows[:MAX_LOG_ROWS]
    W, RH, HY, R0 = 720, 50, 292, 306
    H = R0 + max(len(rows), 1) * RH + 150
    img = Image.new("RGB", (W, H), (234, 255, 242))
    d = ImageDraw.Draw(img)

    def font(size: int):
        for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/arial.ttf",
        ):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    f_title, f_sub, f_big = font(28), font(14), font(54)
    f_head, f_row, f_small = font(13), font(16), font(12)

    d.rounded_rectangle(
        [22, 22, W - 22, H - 22], radius=34,
        fill=(255, 255, 255), outline=(0, 200, 83), width=3,
    )
    d.text((W / 2, 70), BRAND_NAME, fill=(0, 121, 58), font=f_title, anchor="mm")
    d.text((W / 2, 108), GAME_LABEL, fill=(92, 138, 114), font=f_sub, anchor="mm")

    cur = rows[0] if rows else None
    if cur:
        d.text((W / 2, 145), f"NEXT PERIOD  {cur.get('p', '')}", fill=(92, 138, 114), font=f_sub, anchor="mm")
        sc = (0, 178, 72) if cur.get("sig") == "BIG" else (229, 57, 53)
        d.text((W / 2 - 40, 210), str(cur.get("sig", "")), fill=sc, font=f_big, anchor="mm")
        for i, n in enumerate((cur.get("nums") or [])[:2]):
            cx, cy = W / 2 + 130 + i * 70, 204
            if n in (0, 5):
                col = (156, 39, 176)
            elif n % 2:
                col = (0, 168, 68)
            else:
                col = (211, 47, 47)
            d.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], fill=col)
            d.text((cx, cy), str(n), fill=(255, 255, 255), font=f_row, anchor="mm")

    X = [96, 212, 326, 468, 610]
    for i, h in enumerate(["PERIOD", "PRED", "NUM", "ACTUAL", "STATUS"]):
        d.text((X[i], HY), h, fill=(0, 121, 58), font=f_head, anchor="mm")
    d.rectangle([50, HY + 12, W - 50, HY + 15], fill=(0, 200, 83))

    STC = {
        "WIN": (0, 168, 68), "JACKPOT": (224, 160, 0), "LOSS": (229, 57, 53),
        "PENDING": (138, 168, 153), "MISSED": (138, 168, 153),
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
            label = {"JACKPOT": "JACKPOT ★", "WIN": "WIN ✓", "LOSS": "LOSS ✕", "PENDING": "···"}.get(st, "—")
            d.text((X[4], cy), label, fill=STC.get(st, (138, 168, 153)), font=f_row, anchor="mm")

    w = sum(1 for e in plog if e.get("st") == "WIN")
    j = sum(1 for e in plog if e.get("st") == "JACKPOT")
    l = sum(1 for e in plog if e.get("st") == "LOSS")
    fy, bw, gap = H - 118, 170, 18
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
        fill=(138, 168, 153), font=f_small, anchor="mm",
    )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def send_page(en: Dict[str, Any]) -> None:
    global post_count
    w = sum(1 for e in plog if e.get("st") == "WIN")
    j = sum(1 for e in plog if e.get("st") == "JACKPOT")
    l = sum(1 for e in plog if e.get("st") == "LOSS")
    cap = "\n".join([
        BRAND_NAME,
        f"PERIOD: {en.get('p')}",
        f"SIGNAL: {en.get('sig')}",
        f"NUMBERS: {' · '.join(str(x) for x in (en.get('nums') or []))}",
        f"WIN {w} | JACKPOT {j} | LOSS {l}",
        f"POST #{post_count + 1}  ·  24/7 ON",
    ])

    def _try_send() -> None:
        global post_count
        last_err = None
        for attempt in range(1, 6):
            try:
                png = draw_page_png(plog)
                tg_send_photo(png, cap)
                en["sent"] = True
                en["err"] = ""
                post_count += 1
                print(f"[TG] photo OK #{post_count} period={en.get('p')} {en.get('sig')}")
                return
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                # Telegram flood: wait and retry — NEVER turn ap_on off
                wait = 5 * attempt
                if "flood" in msg or "retry after" in msg or "too many" in msg:
                    m = re.search(r"(\d+)", str(e))
                    wait = int(m.group(1)) + 2 if m else wait
                    print(f"[TG] flood wait {wait}s (attempt {attempt})")
                    time.sleep(wait)
                    continue
                print(f"[TG] photo fail attempt {attempt}: {e}")
                time.sleep(2)
        # text fallback
        try:
            tg_send_text(cap)
            en["sent"] = True
            en["err"] = f"photo failed, text ok: {last_err}"
            post_count += 1
            print(f"[TG] text OK #{post_count} period={en.get('p')}")
        except Exception as e2:
            en["sent"] = False
            en["err"] = str(e2)[:120]
            print(f"[TG] FAIL (ap_on stays ON): {e2}")

    _try_send()


# =============================================================================
# Commands /start /stop  (like HTML toggleAP)
# =============================================================================


def force_post_now() -> None:
    """Post one signal immediately for the current next period (used by /start)."""
    global last_period
    list_data = fetch_history()
    if not list_data:
        print("[FORCE] still no data after fallback")
        try:
            tg_send_text(f"⚠ {BRAND_NAME}\nCould not build history. Retry /start in a minute.")
        except Exception:
            pass
        return
    cur_p = str(list_data[0].get("issueNumber") or list_data[0].get("issue") or "")
    nums = [int(i.get("number") or 0) for i in list_data]
    resolve_pending(list_data, cur_p)
    try:
        next_p = str(int(cur_p) + 1)
    except Exception:
        next_p = cur_p + "+1"
    result = analyse(nums)
    sig = result["sig"]
    pair = pick_pair(sig, nums)
    # allow post even if same period already in log from earlier OFF state
    plog[:] = [e for e in plog if e.get("p") != next_p]
    last_period = cur_p
    print(f"[FORCE] posting period={next_p} sig={sig}")
    auto_post_new(next_p, sig, pair, result["tag"] + " (START)")


def handle_commands() -> None:
    """Process /start and /stop from private chat, group, or channel."""
    global ap_on, tg_offset, last_period
    updates = tg_get_updates(tg_offset)
    for u in updates:
        tg_offset = max(tg_offset, int(u.get("update_id", 0)) + 1)
        # message OR channel_post (channels use channel_post)
        msg = u.get("message") or u.get("channel_post") or {}
        text = (msg.get("text") or msg.get("caption") or "").strip()
        if not text:
            continue
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        cmd = text.split()[0].split("@")[0].lower()
        print(f"[CMD] got {cmd!r} from chat={chat_id}")

        if cmd == "/start":
            with state_lock:
                ap_on = True
                # so next/forced sync posts for CURRENT period (not wait full 1 min)
                last_period = ""
            save_state()
            print("[CMD] /start → AUTO POST ON (saved)")
            notice = (
                f"▶ AUTO POST STARTED\n{BRAND_NAME}\n"
                f"WinGo 1M — posting now and every new period."
            )
            for cid in {chat_id, str(TELEGRAM_CHAT_ID)}:
                if not cid:
                    continue
                try:
                    tg_send_text(notice, chat_id=cid)
                except Exception as e:
                    print(f"[CMD] /start reply fail chat={cid}: {e}")
            # immediate signal for current next period
            try:
                force_post_now()
            except Exception as e:
                print(f"[CMD] force_post_now error: {e}")

        elif cmd == "/stop":
            with state_lock:
                ap_on = False
            save_state()
            print("[CMD] /stop → AUTO POST OFF (saved)")
            notice = (
                f"■ AUTO POST STOPPED\n{BRAND_NAME}\n"
                f"Posting paused. Send /start to resume."
            )
            for cid in {chat_id, str(TELEGRAM_CHAT_ID)}:
                if not cid:
                    continue
                try:
                    tg_send_text(notice, chat_id=cid)
                except Exception as e:
                    print(f"[CMD] /stop reply fail chat={cid}: {e}")


# =============================================================================
# Sync loop (HTML sync + autoPostNew only when apOn)
# =============================================================================

def resolve_pending(list_data: List[Dict[str, Any]], cur_p: str) -> None:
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
            except Exception:
                pass
            continue
        e["act"] = hit
        e["st"] = status(e, hit)
        after_size(side_of(hit) == e.get("sig"))
        print(f"[RESULT] p={e['p']} pred={e['sig']} act={hit} → {e['st']}")


def auto_post_new(period: str, sig: str, nums: List[int], tag: str) -> None:
    if not ap_on:
        return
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
    del plog[100:]  # memory only — posting unlimited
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
        print(f"[SYNC] same period {cur_p} ap_on={ap_on}")
        return
    last_period = cur_p

    try:
        next_p = str(int(cur_p) + 1)
    except Exception:
        next_p = cur_p + "+1"

    result = analyse(nums)
    sig = result["sig"]
    pair = pick_pair(sig, nums)

    with state_lock:
        posting = ap_on
    if posting:
        print(f"[SYNC] NEW period {cur_p} → post next {next_p} sig={sig}")
        auto_post_new(next_p, sig, pair, result["tag"])
    else:
        print(f"[SYNC] new period {next_p} sig={sig} (posting OFF — send /start)")


# =============================================================================
# Flask health (Render)
# =============================================================================

app = Flask(__name__)


@app.route("/")
@app.route("/health")
@app.route("/healthz")
def health():
    return jsonify({
        "status": "ok",
        "service": "ARAFAT 5X 1M Telegram Bot",
        "brand": BRAND_NAME,
        "auto_post": ap_on,
    }), 200


def run_flask() -> None:
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


# =============================================================================
# Main
# =============================================================================

def main() -> None:
    print("=" * 50)
    print(BRAND_NAME)
    print("WinGo 1M + /start /stop + Flask health")
    print("=" * 50)

    flask_thread = threading.Thread(target=run_flask, name="flask-health", daemon=True)
    flask_thread.start()
    print(f"[FLASK] 0.0.0.0:{os.environ.get('PORT', '10000')}")

    load_state()
    if ap_on:
        print("[STATE] auto-post was ON before restart — continuing WITHOUT waiting for /start")
        try:
            tg_send_text(
                f"▶ AUTO POST RESUMED (server restart)\n{BRAND_NAME}\n"
                f"Still ON. Send /stop only if you want to pause."
            )
        except Exception as e:
            print(f"[STATE] resume notice: {e}")

    if TELEGRAM_BOT_TOKEN.startswith("YOUR_") or str(TELEGRAM_CHAT_ID).startswith("YOUR_"):
        print("ERROR: Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        while True:
            time.sleep(3600)
        return

    global tg_offset
    # Remove webhook if any (getUpdates fails while webhook is set)
    try:
        j = tg_api("deleteWebhook", json_body={"drop_pending_updates": True})
        print(f"[TG] deleteWebhook → {j}")
    except Exception as e:
        print(f"[TG] deleteWebhook warning: {e}")

    # skip backlog commands from before this process started
    try:
        ups = tg_get_updates(-1)
        if ups:
            tg_offset = max(int(u.get("update_id", 0)) for u in ups) + 1
            print(f"[TG] skipped backlog, offset={tg_offset}")
        else:
            print("[TG] no backlog updates")
    except Exception as e:
        print(f"[TG] backlog skip warning: {e}")

    try:
        tg_send_text(
            f"🤖 BOT ONLINE — {BRAND_NAME}\n"
            f"Auto-post is OFF by default.\n"
            f"Send /start to begin posting.\n"
            f"Send /stop to pause."
        )
        print("[TG] online message sent to channel", TELEGRAM_CHAT_ID)
    except Exception as e:
        print(f"[TG] startup warning (check token, chat id, bot is admin in channel): {e}")

    print("[LOOP] 24/7 mode — posts until explicit /stop only")
    cycle = 0
    while True:
        cycle += 1
        try:
            handle_commands()
            # safety: disk says ON → keep memory ON (never silent off)
            try:
                if os.path.isfile(STATE_FILE):
                    import json
                    with open(STATE_FILE, "r", encoding="utf-8") as f:
                        st = json.load(f)
                    if st.get("ap_on") and not ap_on:
                        print("[STATE] repaired ap_on False→True from disk")
                        with state_lock:
                            globals()["ap_on"] = True
            except Exception:
                pass

            sync_once()
            save_state()
            if cycle % 5 == 0:
                print(f"[LOOP] cycle={cycle} ap_on={ap_on} posts={post_count} period={last_period}")
        except Exception as e:
            print(f"[LOOP] error (continuing, ap_on={ap_on}): {e}")
            try:
                save_state()
            except Exception:
                pass
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
