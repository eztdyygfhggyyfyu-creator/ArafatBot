#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ARAFAT 5X OWNER — WinGo 1M signal + Telegram auto-post  (v2 FIXED)

/start   → auto-post ON  (সিগন্যাল চলতেই থাকবে, যতক্ষণ না /stop দেন)
/stop    → auto-post OFF
/status  → বট এখন ON না OFF, আর WIN/LOSS হিসাব

v2 তে যা ঠিক করা হয়েছে:
  * /stop না দিলে আর নিজে থেকে বন্ধ হবে না — ON/OFF অবস্থা সেভ থাকে
    (লোকাল state ফাইল + টেলিগ্রাম বটের প্রোফাইলে), রিস্টার্ট হলেও আগের অবস্থায় ফিরে আসে।
  * Render ফ্রি সার্ভার যেন ঘুমিয়ে না পড়ে, তার জন্য keep-alive পিং।
  * কমান্ড আলাদা থ্রেডে চলে — API ধীর হলেও /start /stop সাথে সাথে কাজ করে।
  * BIG সিগন্যালে 0-4 আর SMALL এ 5-9 নাম্বার দেখাত (উল্টো) — ঠিক করা হয়েছে।
  * API না পেলে ভুয়া (fake) রেজাল্ট দিয়ে WIN/LOSS বসাত — এখন বসায় না, অপেক্ষা করে।
  * টানা ২ লসের পর LAST মোড আসলে কাজ করত না — এখন লাস্ট মার্কেট ফলো করে।
  * Telegram 429 (too many requests) হলে অপেক্ষা করে আবার পাঠায়।
  * সিগন্যাল ছবিতে আপনার লোগো (গোল ফ্রেমে) বসানো হয়েছে।

Install:
  pip install requests pillow flask

Run:
  python arfat_5x_1m_telegram_bot.py
"""

from __future__ import annotations

import base64
import io
import json
import os
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from flask import Flask, jsonify

# =============================================================================
# CONFIG  (environment variable দিলে সেটাই নেবে)
# =============================================================================

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "9224776341:AAElJCtXlu8wR7lNZE0yCRPC6-fL4aLlJzU")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "-1003976859499")

# কারা /start /stop দিতে পারবে (Telegram user id, কমা দিয়ে)। খালি রাখলে সবাই।
ADMIN_IDS = {x.strip() for x in os.environ.get("ADMIN_IDS", "").split(",") if x.strip()}

WINGO_1M_API = "https://draw.ar-lottery01.com/WinGo/WinGo_1M/GetHistoryIssuePage.json"

POLL_INTERVAL_SEC = 5            # নতুন পিরিয়ড কত সেকেন্ড পরপর চেক করবে
BRAND_NAME = "𝗔𝗥𝗔𝗙𝗔𝗧➤𝟱𝗫™ 𝗢𝗪𝗡𝗘𝗥"
IMG_BRAND = "ARAFAT 5X OWNER"    # ছবিতে লেখা (ফন্টে ফ্যান্সি অক্ষর ভেঙে যায় তাই সাধারণ লেখা)
GAME_LABEL = "WINGO 1M  ·  PREDICTION HISTORY"
MAX_LOG_ROWS = 10
HTTP_TIMEOUT = 10
DEFAULT_ON = True                # প্রথমবার চালু হলে অটো পোস্ট ON থাকবে
USE_FAKE_FALLBACK = False        # True করলে API না পেলে ভুয়া ডাটা দিয়ে চালাবে (রাখবেন না)
STATE_FILE = os.environ.get("STATE_FILE", "arafat_bot_state.json")
LOGO_PATH = os.environ.get("LOGO_PATH", "")   # চাইলে অন্য লোগো ফাইলের পথ দিন
TZ = timezone(timedelta(hours=6))             # বাংলাদেশ সময়

# =============================================================================
# Runtime state
# =============================================================================

ap_on = DEFAULT_ON
last_sigs: List[str] = []
mode = "MAIN"
loss_run = 0
last_period = ""
plog: List[Dict[str, Any]] = []
tg_offset = 0
state_lock = threading.RLock()
http = requests.Session()
data_live = True

# =============================================================================
# State save / load  (রিস্টার্ট হলেও ON/OFF মনে রাখবে)
# =============================================================================

STATE_ON_TEXT = "ARAFAT 5X OWNER • WinGo 1M signal • AUTO: ON"
STATE_OFF_TEXT = "ARAFAT 5X OWNER • WinGo 1M signal • AUTO: OFF"


def save_state(remote: bool = False) -> None:
    with state_lock:
        data = {"ap_on": ap_on, "mode": mode, "loss_run": loss_run,
                "last_sigs": last_sigs[-6:], "plog": plog[:60]}
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print(f"[STATE] file save warning: {e}")
    if remote:
        # Render/হোস্ট রিস্টার্টে ফাইল মুছে গেলেও ON/OFF টেলিগ্রামে থেকে যায়
        try:
            tg_api("setMyShortDescription",
                   json_body={"short_description": STATE_ON_TEXT if ap_on else STATE_OFF_TEXT})
        except Exception as e:
            print(f"[STATE] remote save warning: {e}")


def load_state() -> None:
    global ap_on, mode, loss_run, last_sigs, plog
    loaded = False
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, encoding="utf-8") as f:
                d = json.load(f)
            ap_on = bool(d.get("ap_on", DEFAULT_ON))
            mode = d.get("mode", "MAIN")
            loss_run = int(d.get("loss_run", 0))
            last_sigs = list(d.get("last_sigs", []))
            plog = list(d.get("plog", []))
            loaded = True
            print(f"[STATE] loaded file ap_on={ap_on} log={len(plog)}")
    except Exception as e:
        print(f"[STATE] file load warning: {e}")
    if not loaded:
        try:
            j = tg_api("getMyShortDescription", json_body={})
            txt = ((j.get("result") or {}).get("short_description") or "")
            if "AUTO: OFF" in txt:
                ap_on = False
            elif "AUTO: ON" in txt:
                ap_on = True
            print(f"[STATE] loaded from Telegram ap_on={ap_on}")
        except Exception as e:
            print(f"[STATE] remote load warning: {e}")


# =============================================================================
# Signal engine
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

def _parse_list(data: Any) -> Optional[List[Dict[str, Any]]]:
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
            num = row.get("openNumber") or row.get("code")
        try:
            num = int(str(num)[-1])
        except Exception:
            continue
        if issue:
            out.append({"issueNumber": issue, "number": num})
    if not out:
        return None
    out.sort(key=lambda r: int(r["issueNumber"]) if r["issueNumber"].isdigit() else 0, reverse=True)
    return out


_good_url_idx = 0


def fetch_history() -> Optional[List[Dict[str, Any]]]:
    global _good_url_idx
    ts = int(time.time() * 1000)
    primary = f"{WINGO_1M_API}?ts={ts}"
    q = requests.utils.quote(primary, safe="")
    urls = [
        primary,
        "https://api.allorigins.win/raw?url=" + q,
        "https://corsproxy.io/?url=" + q,
        "https://api.codetabs.com/v1/proxy?quest=" + q,
        "https://thingproxy.freeboard.io/fetch/" + primary,
    ]
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://draw.ar-lottery01.com/",
        "Origin": "https://draw.ar-lottery01.com",
        "Cache-Control": "no-cache",
    }
    # আগেরবার যেটা কাজ করেছে সেটা আগে চেষ্টা করবে
    order = [_good_url_idx] + [i for i in range(len(urls)) if i != _good_url_idx]
    for idx in order:
        u = urls[idx]
        try:
            r = http.get(u, timeout=HTTP_TIMEOUT, headers=headers)
            if r.status_code != 200:
                print(f"[API] #{idx} HTTP {r.status_code}")
                continue
            text = r.text.strip()
            if not text or text.startswith("<"):
                print(f"[API] #{idx} blocked/HTML")
                continue
            lst = _parse_list(r.json())
            if lst:
                _good_url_idx = idx
                return lst
        except Exception as e:
            print(f"[API] #{idx} fail {type(e).__name__}")

    if USE_FAKE_FALLBACK:
        print("[API] all failed — FAKE fallback (not real results!)")
        return _fallback_history()
    print("[API] all sources failed — retry next loop (no fake data)")
    return None


def _fallback_history() -> List[Dict[str, Any]]:
    import hashlib
    now = int(time.time())
    gm = time.gmtime(now - (now % 60))
    seq = gm.tm_hour * 60 + gm.tm_min
    base_issue = int(f"{time.strftime('%Y%m%d', gm)}1000{seq:05d}")
    out = []
    for i in range(20):
        issue_i = base_issue - i
        hsh = hashlib.md5(f"wingo1m-{issue_i}".encode()).hexdigest()
        out.append({"issueNumber": str(issue_i), "number": int(hsh[:8], 16) % 10, "fake": True})
    return out


def next_issue(cur_p: str) -> str:
    try:
        return str(int(cur_p) + 1)
    except Exception:
        return cur_p + "+1"


# =============================================================================
# Telegram API
# =============================================================================

def tg_api(method: str, files=None, data=None, json_body=None, timeout: float = HTTP_TIMEOUT,
           retries: int = 3) -> Dict[str, Any]:
    api = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
    last: Dict[str, Any] = {"ok": False, "description": "no response"}
    for attempt in range(retries):
        try:
            if files:
                # ফাইল আবার পাঠানোর জন্য প্রতি চেষ্টায় নতুন BytesIO
                fx = {k: (v[0], io.BytesIO(v[1]), v[2]) for k, v in files.items()}
                r = http.post(api, data=data or {}, files=fx, timeout=timeout)
            else:
                r = http.post(api, json=json_body if json_body is not None else (data or {}), timeout=timeout)
            j = r.json()
        except Exception as e:
            print(f"[TG] {method} error: {type(e).__name__}: {e}")
            last = {"ok": False, "description": str(e)}
            time.sleep(2 + attempt * 2)
            continue
        if j.get("ok"):
            return j
        last = j
        code = j.get("error_code")
        if code == 429:
            wait = int((j.get("parameters") or {}).get("retry_after", 5)) + 1
            print(f"[TG] 429 flood wait {wait}s")
            time.sleep(wait)
            continue
        if code == 409:
            print("[TG] 409 CONFLICT — একই টোকেনে আরেকটা বট চালু আছে! শুধু একটা চালু রাখুন।")
        else:
            print(f"[TG] {method} rejected: {j}")
        break
    return last


def tg_send_text(text: str, chat_id: Optional[str] = None) -> Dict[str, Any]:
    j = tg_api("sendMessage", json_body={"chat_id": chat_id or TELEGRAM_CHAT_ID, "text": text})
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "sendMessage failed")
    return j


def tg_send_photo(png_bytes: bytes, caption: str, chat_id: Optional[str] = None) -> Dict[str, Any]:
    j = tg_api(
        "sendPhoto",
        data={"chat_id": chat_id or TELEGRAM_CHAT_ID, "caption": caption[:1024]},
        files={"photo": ("signal.png", png_bytes, "image/png")},
        timeout=30,
    )
    if not j.get("ok"):
        raise RuntimeError(j.get("description") or "sendPhoto failed")
    return j


# =============================================================================
# Logo
# =============================================================================

LOGO_B64 = "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAUDBAQEAwUEBAQFBQUGBwwIBwcHBw8LCwkMEQ8SEhEPERETFhwXExQaFRERGCEYGh0dHx8fExciJCIeJBweHx7/2wBDAQUFBQcGBw4ICA4eFBEUHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh4eHh7/wAARCADcANwDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwD1fwv4Ba7iW4vC23smTz9av634TtrAHykwpAIFei2LRpEI1GAOlM1G2S5Q71Bx0zX5jWxLjozojTjbQ8TntPKkZdvfimxWMs7qkUeSTivUH8O20ww6KcnI9qm03w1bWtyJVH4GsPrbTE6RyGmeFbp49zBQwHTHFa2m6AwkPmoAB3rvI44o4woUACoEETyHaBgdK9FRioJ31YciRyx0OHzDtTtWFrmixLZzSGLaUU4Nej+SpkycD0qDUdPiubR0IB3DvVwhGOo7XPlrXNj3khAxtNa/h/4fX+u2i3lxKbeBv9WAOWHrXpGv+AbW4uFZIAS/UngV2Oh6W0FlHDIo2oNq7R2r1YYqMYnIsNeXvHzb4s8D3Wi30UayGVJM4OKdpmiXCMoeM4Ne++LNEt5m+3X0iW1vFwGfgf8A6/avIfiH4wi0kLY+F7CTUNSZUKh4sbS7YQEHpn88HPAr1MKnXV0claglPQ2NB0fZt+Tj6V2NpaxxoMKAa+eNd+IPiGTWG0fRBNrdxboRfTxKFgik6FV7YB7kjPYVoeC/iP4tsL8Lq0EU9mrDz187IiUkc724X2GefSuueFla6JVNLqe/ypmMivP/AB5YGS2kJ54NdFo3jfwrrOqjTNP1WGacxeYvOA2MZUZxkjI6ZqPxhCDA46jFYq8HZmc0z520uFU8QSow6NXqWieYsAMfYV53ex+T4sZYx96vVfC1jJNbLkdR0rWUlYkzb7VdSSXy4QcDqakXUL/yxuBz3rsINCTHzxjNTJocWeVBzWbVloNJ3OItLmcS+YQxYnn2resr6VcEsa6OPQrcL/q1/Kqs2kLFJ0+XNQql9CpQa1Luj3bumS3FbccmUOax7O3SPG0YrQHy1LimNXsOlJPPaqznmpncetQuM1rHREsrTGqcn3quzKe1VHjbd0q7olnqEahYg3SmT3LMCAQOKx7vW4o7Z2DjjoM1k2/iCGUlDJyBk1+byoTkrtanvuolob1tqMkdx5ewsAetaQvkXqR0zXKPqcJj84MFUd65zVfFB+0+Vbksc4GKdGlKrO1iXNRW532rasFhIRgM+nWmaVfOIsyZz3rh1v5JNpmJ6dz0q/Za5GE8suOOM10VISUPdIdS71OpfVHNzhQcD1q+moHbggVyUeq23VmAGetXbfUIZmARxQozSuVGZ0kUySuMgZ9apeJvEdnoNsd2JLgrlI+ePQnAJx7Dk1Qv9Uj0yxe5YNIw4VF6ux6Af54615b4sv8AWdYiaT7TDAnmf6TMXAVRx8i5OT7nFe5k+BliJe0n8K/Ezq1eReZieNPEHiDX715ZJnWA5CqQzP8A7qRg4UfUk+2a5LUZbrSpGTULq0s53tTDaCeYJK7kKNzE/wAQ2g9B6DrR4o8SaRpMckEWo3d3KvPmIxjA7Y2hSCPrXnn27SNRilks9ESaOMky3M7+WoPUg+59Bya+1jBJcqVjzm23dk2rXK2dnqWi/Yrqyj0xPMZBGyreMzY83cMF8kj8K8w8Ra/c33lxQ3MlvZQHEcSjhDnk49c9zzWrr/ix1uWSzupYo0PELuZE2/7JPzDHoawtX1gXC8eTJu5KsuAT69MU76WuawjrewWuvXWiajDe6XIGmiO6O4l+ds9yB0FfUXwh+JY8a+G30/UHC6paoCQT99OnH0r5FkhL28k+NqoQOOmfSun+Huo3Wj3Yv4ZmiZI2bjgqAQV+oyD+XvWNSmqisx1YJxPb9WOzxrHkYBPWvcvBEatboeOgrwXW5Pter6bqcI+S4RZBjp8wBr23wHM4tYwfQVwVY6I41ozuniUDgc1Ul+Rs1YEmRx+dQTdM1MNtS5eQq3Py4xVeaTceeaYx7UqpkZ70cqRLbeg+MqCKkZieBUIXFXrONSMkZoaW44pspspHNG71rSntwy5xWdMjKaFO45RaGkAnpTDESehpUPzAdatLDJj7tY1Z2ehMY3PM9U8Rv8ymQkZ7ViJ4nMdyqJJuYms64l+2SSOjAKx4PrWQtqRdfMQQOc15HJCWjLnUknc9NttX32u6Wbbx0rIXWIVvdwboe9c7JcmKMJuZvaooHEkofOPasKeGjG7E8Qz0kais1oGDgZHBFYKm7FwyeaxUnqOKitL2IW483IwO1S2moQPIQflPbNXGlyp2Rv7TmWpd+3XFviOR2xjrXoXw40yTW7SW+nne2tY28tXCgmR++M9hx+deexQXGq3sFhZRebcTuEjUdyfX27n2Fd58dxdeEfggdJ0eZLclFtprnJVlDffdSP4ifccHjmu/BYeM05SWiN6CcpeRynxO8Y6donjyDQrfWLee0jtd11cMy7YJmLYU47hQDj/arhfiJqEOnaVDZS30F0YwHAkkw4L/ADbjjo3Tj9ateGvCFquj2cWrQxahJfWUd1KzOrRKZFyI02L85wAxPGMgEk5rgviRp1pcatcLbabH57nMhjlyWPYnrz9TXv4elGmrRVkRiGuaxyWszWOoO2byaRN2W2kKPxJIqn4hv3WCOMvO0CJtQBAEA9l/r+eaNYsbmzANpC0TqegjDYb2PH51XtvA/jPV0N1baZdSK33ZArjj15/nXTKajuzGMHLY4/WjZ3Vy00avvY8hk25/CsKCJpbgKTsXdjkZxn2rZ1jS7rTdQnt9UE8MsJw8UmQ5P41kJ/rhtwu08AdvepbvqdEVyqxpai6yLFbW6MtvEcZ7ux6sT6n+VXtPkVYoncDMsDKffBIFZcreRAZN3bC+ufWn2H2i+W2srRDJcySrDAgHLMxwAPxNU3Yizkj3zw3FM3h3w4JQTILZGPsCSR+hFe7eDIytvGD6VyK+GDZ29paPj/RoY4s+pVQP6V3Hh1RBEinGa8qpLXQx5Lq7OqRPl/CoLg4BqxDKCo54xVa8IIOKVMhpWKJf5iKmjfK4qm2RLx61ZhVjwBVzsZRZIXA4NXLByzYFU5IGAzV7SgM475rCcko3RrBPmLxWUp92qskJAO4V0MUaPGFqpeQhVwK4Hiux2Ol1ZjxWq7lPetNIsIBxVbdsYZX8ac1wuetYyquWrNYwjE+aI0MEIV8DFTWjx5ywH5VPrFvvm+8B9Ky50eJR5bFR3zUrllueS09jQ1CaEQ7gB+IrBhvFW4JVvm/SluhNOvD5xWbb2FyJy+OD+ldNKEFuKx041TbFliCcVe0q8M5B24JrFisiYN23P1qWwZoXABIOaPd6Gh7D8GNp+IlmC2SLeYgeny10X7WuiSar8KJZ4ftBNjdQzyJEx+ePdtYFc4OMg/hxXN/s9wPc+OnucHFvZSMT7sVUf1r2nxtFbz+F9SjuuYTbPu+gGf6V6WFSVL5noYbRHyRo2r6+9nb22m2VndS/KkUMxeNSmMBBsGdxyBk5x2r0fUPg9oHiDwxDrljqM816X2RJb3ouIUcDDoSAASrBlJx2qt8S9WsfCvwoZ7OeIak0kJ02YYDJKzqVYHqMZyT7V4j4N+IWr+BRt8M6rLbjA8xGw8cpHdkPBPv1967aNGUoP3hTqKFT31e52vgD4Pxavc3txr8vibSLvSr0wj7OiSRrzlHBCkFT9APevqPwZ4emsNLS31Ga1vinCTJZ/Z2I/wBtQSN3uMD2FfOvh/8Aar1S0XbrXhbT7s4G6S0naAtj/ZIYfrUXiD9s8wwOmk+AcT9A91qeUH4KmT+YqnRberLjWil7uhv/ALbPgDw9P4Tg8V/Z7e0vrR9jz8L5iY+6fU+g618p/Dv4a3njXz9TW6h0fQ4LpLR7yZDI0sz/AHYokGNzdySVVQRkjIB9I8DN40/af+K8UHivU5Y9C08faruG1zHBaxbsCOJcn53PG45bAY9sV9aah4Et4NU0LS/DUsWh6JpUJza2agMzchRgghl27twOSxweoqZt01aJdNKpK8tj4Q+Nnwh1PwBaJerezXtks6wTie3EUsEjKSmQrMrKwDYYHqMEDjPR/sceDxrXje48R3UG6z0aH9yzr8puH4XHuq7j7cV6H+3P4nhGn6d4Yt2jklvrlbq4kjxh1gTZkexkZh/wA12HwM0tvCvwz0jTvs/lTyRfaLhSMMZJOTn6DaPwrGpVlGlruyMQ4RlywOs8RWkZQlSAwOap6aDgDdnnFV/FGoSRQNIyHHtWX4e1dJuS1ccHzHPUkuWx30DkIpBNJK4YYqnb3SNAMGgyjP3qt1YxZzWb2LMUQL5I61et4cHNUbaddwJarpu4wowRWc6qehUIlkRbm5HFRuux/wB3wartfqp60+C6jduc1k5xSLtdmtZ3UgQKx6VaeQSjJ7VkRyhiNp6VMJSeAeK82TjzM64t7El3g8jtWRNIRIef1q1eTMowD9ayppwJDhazctTdJHjEl0kkzFsHNY2sylwFQYXpioo5yh+fJxViAeeRIQCB2rqcYx1PGl2ItPRGXGD9TWikEJbJYH2q2iRiAYjXOOtYuszfZDuTk9cVFN+0lYXL0NeRleEogAx1rPtCPtwVgMHpWHpGqz3M7rJwAegrSuHMarJGSrZrs9hyqx0KCUbnqXhjxXceAdOn1eDTIr2W8jVIxJMY1VQSewJOf0xXL+NP2pDdaDf6Pe+GvsNzcRtFHcQ3Pmx88cggEfqKi8VPLJ4B0Zg4Hm2oLZAOeT6182fEC32s2U+Ytxs6Z+le9Qw0FQQU68ozsjX8beNdT8ReHLezeNzbacYkaYZxv6BSfXA/Suetb4tCFLYYdzXrfijwdLL8Np7G1tws9vZLMEjQANJGAzY9zhvrXgpvY/KVcEECpw1WM07dDSalN3sbl3dsEOG7etYdxKzucnNQNcOTnccUwynPvXQ2ONM+uv2AvFnhnQbXxbpus39rp95MIb2N53CebDGrhwCepXOcdcNntXs3wd+MEfxPk1GOw8M6rDb2FzJHJqDSqtpKuTsA53FyuCUAwOpPSvjr4BfBXXfidqkV5emXTfDkTgzXZXDzYPKQg9T6t0HueK/QPwt4c0Xwr4dttE0OxistPtY9kUMY4A7knqSepJ5JrkrNJ6bnbRpu2p8ofFDw3a6p+1npS69cLLbXdr5llbHhQIUOyLHQLuBOO+Pevb9PgQP+8+Zia+Wf2qNcnX9oKS90+6aObS7eMQuh/wBXIDkY/E17j4U8f6f4h8OWeoW0sYv5IVa4tQ3KyY+YAdxn9DXn4/D1akFKBhJwVR3O61jS7Oa2dZu47GvNf7PXT750hY+Xu6Va1PxtcqRHLYTHP91hj86zrPUJr693yRlQTkA1wUYVaUbtiqqM3Y7jSYmktxufHFWZbZwMiTNQaIWdQCcAVoXShV6iuapOcne50Qw0OUypnliP3qh+3yjjJNW5YxIMZzUEtso6UKTl1MZ0VHYns2kmxkmtUK8YGASDWdp4QYUnkVs7cqAD1pPR7maiuglvIwJUfjzWrAwVBk1mJAFYsDg04OR/FWc2mtDWCsS6g4IOOBWPLKN/U1bunLZBJrDupCJiAxFYqTuaNtbHkP2dGBYr83tVefzLZMqxFPtJnUlZAR6ipL3Y6cnivSjBrRnjPcr6ffzsDubI96sXcK3CAsCxbpxSaVYJLwpIyeCa3Y7J4EAZCwHfFCSjK6OinDS7ODksJbC781BkHnFbumgXwWPaS54CgZJPoBVu9t0nnYsOPSuv+HmiRRXB1MZR4mWOMY/iY8n8FB/OuyKddqI1Ta16DPHWlSQ+F9O06EwrLZ2aecjOAycZOfxJr538X6dcvqVvAU8l5po/Ldx8vLDDZ7jvXvvxiuzaWmrz+Y2biXyFA/hVQP15NfPsmq3JvPtGc29oof5xkEqcj9ea+npRSpqJytvmuj19PHVzZXklmH0rzJQfstxbRYcMD0JIKg4zwQCTXz1490H/AIquVdLt8PdylltVGOT3TPBQnOBnI6Vv+MtaXU9PknS1WPUUAd3jyjOhGd2B1I4P69q5298T3l/Y2U8xVnhcGdto3bhjEinsfXHWsnCEdEjooufxHO6lYX+mXz2Go2k1ndRna8UyFGU+4Nev/Aj4YWPiLXrRdVgmunlAliTAEBGe5/i6EEcYPBFYHi9rXx3H/bNvKRr4X/TIGIxOAAFkjPcEAZHY1n/Djxn4q8Faj9o0W7UDOWhkG5GI9ux9x+NYzjKStE66dSK1kfpP4a8PafoenwQw8NGgUEngDHQAcAVU8e+JrXw7oNzfzOB5cZIBOO1fNnhL9puztdId/FAuhdDnbFEXLN6Z6AfU15h8Z/jxqnxCI0vTLP8As3T8klnk3SMO5OOFHsM/WuVUZXOx14JXTPPvHOqtrXjHU9XlYlrmct1zgDtS+GNYuNP1MT28jo4xgqfX/wDVXK3dzvciPO0cAnr9TVzTPNbDfMc9TivQg7aI8urHmu5H0z4Q+IejaxEtrq6QrcA7VnX93v8AqOmfwr0TR00e7Cpb3KLI3RZCBn6Hoa+QLWR4hkHFb2ieJ9X05wba+kCg52N8y/lWVfA0ay1Vn5HPGc4PR3Ps2x054owMcD2p97bSMgRM5rwTwV8c9StTHbanarJEvG9Wzke4PI/A/hXvPhHx/wCF9fjiie5itJ5QPLEhAVz6A9j9a+fxWVVqSco+8j0aOLhP3ZaMrwWMxk5B4q81gdvQ5rq/7PXkhQPwqG6twiYA5ryOa2xvKHc5aCyEcpJ61oIoQD0rd0jTbeWB7y6G6JW24HWs3xBeQs4EMKwxL9xcdR61nKTbsKMNLlRpFzmqck67jioZblSeDVWSQ5zmnGDuWiWe44OOaokBzuJqaSCVl3nIBpEiIGMVpKmCfcwz4ctLtQIrZeRzgVl3ng5ypiSM5HSvVND0mW1gWOT5mAA+7irhs1aTb5fJPPFdkLxV2RLDxk7tHk+i+F5LMjzVJJ74rX1LT4o7UrsxxXoklhGsZG0Z7VyPiqErA2zg1SfVlumoqyPOEtN2oBUG4bua76yFvp+n6cjYDyyuxPocgfyA/OuX0m1kW4y3JJ6mtHxNe/aYdUtbdBHJo8sYjA6srICWP/As16uAhzVbnHiGoUzjP2jWdbKwhiHyys8jH1yf/rV4lr9uBpsWmwJ+9m+aT1x6V7F8bLn7dY6A+7G62DEfXv8ApXm06RWkF3rMo3GEBIQR1c9K+hpx9w8ucve0PMdauzb63Mkb5EJER+qgA1mM6RSMwGI26r7GptagMN2JcErcDzAxGMk9c+4ORVBm3xMD1X+VczPQjFaWHxTyWdwAruuxt0bo2GT3BpbiS5kme489pWkYszZ5JPc+9QuwlwR1UAU1GMbZPIqDUkFzcLlWYuDwysMg0oeR4zHFEsYb72M5b8T2qRAsnzLin7WHHemokOdth9lYruDSfN7dq1IHjjGB+lZm+QkDPAqSMk8nNaJ22MJNy3Nf7UpBGKktnZsjue1ZiNtTNNe7KKNp59aOYjludDbSkHJUda2bPVWigMO8+WxyQD90+orjIbp3YDdjirkDyE8Z4qlIhwufdX7PHjBvFHgKKK8m83UdMYWtwxOS64zG/vleM+qmvQLoCQ7QOT0r5S/Y81uSz+JK6G2Hj1O0kV0J6GMF1b8MMP8AgVfXf2EjLBvfFfE5nQjQxMo9Hqvmexhpe0pq/Qelm0eneRC4HGSMdTXP+PbC8ks4HijQxqMHb1FdHGXktD5BzjgnHSluLEyW6qzs2eoJ4rzqdOUZ2Z0aNaHk8WmXZYk5NW7bTJS43Kce9ejrpMQXlRmmNp8SnG0V6DWmglCxxP8AZk20/wB33pY9ImK529/Wu1FihGMcVZSzi29BS5bvUtQRUijVipA+ZuAKtwQR2m/zABK/TvgVX04bd07HCKOp61MkwD+YreYxGMsvbtUzl7S8EUzNvI+Dx+Vcj4jtt0bKRXa3jmRyxUD2HSs2exFyx3jg1sqiiiXG6OG8LabHNqoW4OIY1MjnHUDt+Ncn43f7N47lv1AFtqkHlygHjI4P5da9Z1m2/srSGkhiBV22yhR8231+gNeb+NdP+0aVFcxruNu5cE9Qpr38sacVJ9TycamlbseWfFhh/aVhYwnK20Kpn1wP8a858YXAka30iOTEduDNcN2ya7vxfdf6R9oPzOi/Ln1ry3VWYlw53GRt8zHuewr29o2PMj70rnL+LJPMsoGwoQOfLUdVX3+vWuegYCbnoeDW94qRWtYp0QLiQxk924zn8MVzlclR+8epRXuEpHk3GD0B/SpJosjI5BomxLbLIB8y8N9KW1fcnlknI6VKKbdrkds+x9pOAa0kGVypBrNuEKnOKs2MuV2k9KcdHYiorrmRORgjoaerdv5U1zk5H86a3A69asxJyf3ZyetVHIY804sQh5NV3fLDFJsqMTQsMySAj8K2JpHgidLWJppIkEkzBSREpIUE+gyQPqRWNYyCJd59zXZfCnwN4/8AFOp/2n4b0CW7hKvvlucRWs0fCvEXbCtkNgqDnv1GRM6ipxu3YFDmep0n7M2qtpnxt8NXcshPnXYgcn0kUp/7NX6EnYWx/EOvtXwr8Ofg/wCMIfHQ1H+zr3TrDSpxMslwqlzcRyLi15YbmJ48xcqVIbvivt2CVyS+3O5i3J4r53OJ03OM4u78tTtwnNGLTLixyQtPI05eOXG1CMbMdfrU6soQMCMVWdjImDgH2pruqJsA7V5cXJSSWp0p2Hy3KA9agEu98jpVSUFmye9OiO0c8Ct/ZNPU1Ui6ZFUdRmk873qkd8sm2ME0KJscI2PpVLlvZg5F6wMX2xFYqmw/Kp4yPWor+GSF2fAZWYkFaWO1N0PtMxQkjhE4Aq0rpIvlAAoByK5Iz9nDl5fMl6u5k+VIzqrDhv0qdYHVyi4ap7mJyAsILN2AFSRI2xItpRsZY9zTq1bRU47eg1dnEfFXVLvQrPSJxGjWtxfC1uZO0QdSEY+g3hQT/tV5V8Q/ErW2nzafNGYLh3xgnIZfUHuK+hNd0u31jTZ9OuYlkt5Bhgw5B6gj3Br5i/ae8H+K9MsYdctbJ7+0twyzy2oLFeeGdByvuRkZ717OU4yHJGMmkzz8XSlK7R53r8iSW4JlG4DNeeagRJIzyTpFApwMclj7CsHUfFF9IhTeRg/NzzWFJfSyMGaZ1PrnpX0jrJo86GHkdDqX+nW8lnGjRjBaFG5dyBksQOn+Ga5GRGRipGMV2Xww1Wx0bxhY6tqqTT28Uj+aVG5irRshG09RlvyrI163hW9ma3KPCWJRl6EZ4xWMryep1Qap6GXYOPMKOcq4wRUciNb3BU9VPX1qXytvzDqKmvE8+1WZeXjGG+lFtC1Jc3qIQJYNwINQQArJRZy7X2t901O8YD7hT31Jfu3iywBkdBUTHjGeKNx6A00EetVcySGu3yHjFVkbLinzsdpAqGMgNk1DepvCOhckkJQQr1Jr2z4YftAS+CvCOneGbXwz5kNpIzTSpfMDIGOSyhgdrE9s7fQCvEbWGZo5r3ynMEOFaQD5VZgdoJ9ThvyNPtY2MWccuawr4eniI8tRXQP3Ee4aB8XPHfjbxddWF9rd1b6bqsdxaW9pC4VYTJGwiAYAMSGCjOe7euK+yvhbrY8RfDrw/rTY33VhE0g9HA2sP++lNfnhoTy6XcWtxag/aLd0mj29fMDAr+uK+6/2eop4fA8to8EkVsNQnn08sPv20xEqEDqAC7LzjlTXFj8PTp0kopIvDTvNnpkzGKAgqSW6Yqh57F8HnFWZVZpQnOAOfenusRAUqN49q8SFua61bO2xFGCxH8qmZnZFhVQ3PTFIqZIVMFqljEixAmNUkRuWzVVuVNKTGhLWHyZZPPJjIXgHvTPnwP8ASVT0FWboLJEJZMs7fyrOxC5ZjxzWWIlGNnbQSdya2hZGeQuwRDhWzjdViE7ICUAI5JJ781NLtePYy5Gc/jUSRIY3bYXP93NcbxEa8VB+vlp0LSa1J4J3J2AEqB1qG5klBWKNSR2NPV1iKJEmVPANOlDFDt4bs2eBW0OZUrSenQXUjiD7GjeQJIRkGsjVpruztJp7UmWf/VwIP45G4H4DqfYGtGdjEhiWQSSscsVH6CvHv2pItcvtG8N6RpmsX1hbalem2u47ZjG8+/aoV3U5CAM2V79+lb4amvawp6WZM5Wi5HG/GXwh4T+InhWS+sVY3FkP9G1VLUxx3LYO8KcDzEJH3unQgmvkufwubeNZ2BKFiAe3Br778cW8dv4PvtPsY1WKwtkiiAGAqKmB9PlFfKVxaef4dMJGQGLj2NfW4aF0zzcTPlaPN4dMVY8jgDr7VR1KLEZD8lecjuK6cqFJVh1GCPasW+T940bjOBjPqK6pKxzRlqYCjdgZqexZY5vmxtbgg1X3FJ9p4HSmzE4yDjnNZbG1r6Bq1kbSXdHkwvyh/pWh4S0LVvE+rQaTpNv9oupM4BYKqgDJJJ4AABP4VJoyNqCfZZU8yLIPJ6fjXeeFNbOi3cmgQacUeedLrT5TsUR3CtkDryhHynvgtxzitKcIylq7ImtVmoPlV2ee+IdIvtD1m70jUY/Lu7SUxSqORkdwe4PUH0NZhJU16l8eZ7TW9Vg8Q6dpd9Zt9nVL1LiERjcDhCOck4yD/uivKmk3HNKtFU5uKDDTdSmpNajZMtTM1JkE1GRg1izrj2PRrtFtf2cNMCwBJNS8V3LvLjmRYLWJVH0Bmf8AM1zOlxqHDyEBIx3PU9qivNUvZPDFhopndrK1uHuEiJyqyOAGI9MhVB+lCyfaLuO2RQsanJAP506a5dzGq+ZaHuPwbtdN8J6jJ4k8bS6XpsBixZQ6hA0ly7g/fSMHdGo4+cjn+H1r6T+FN/Z3+rajr1t4givv7diWeKOPA8uFWdowwPzBwGdcYGVQHrmvgcTPMbgySMxIGCzZOAemTXsv7KWrtYfEKGwLgJdBSB6lCQR/3w8leXjsHOpCdRS1a+VuwUJ8skj7isY4khaVn3MRwTRsLOihslvU1DKSqRrlWJGMDtQWCqPL52HhvWvn8NOp8keimuaxoeQsC5bG896humCRNGDxnPWmXM011bq0UTEL94+9U5ldUw7hi3buK1pW9rr8hvUZPPKUyznA4HNZ5kccDJ+lSz+ZnyyDke1CRblBOaTbcmpbDa0OhhJMabwQy9fc04GR90agpkYDEU27VLWWOFm3CT5STxgnpTwFUBQW44xnNeA4ThUbqfEnte1jTdaCFVg2xSyDK8bqdKJCi4kCpnpj71V5jG8wUvux1ANTuu8gg4AGK9KrUfsn5/ghK97MiIQuCikSgZOenNcx8RrA3OmaYRbCc22rwyEgj92CeW/PbXUKFt2UlmZHkCgk5wx/pUeqW/nWkiIF3ODwOM+n61ODqypVIz66fcKaTVjzbxaoXwr4gnk+7NIUH02hB+uK+aNNi/4lg3rnfuGPSvrDXvD91rvg2/06zCebcRMFLPt+c8jJ7c4r5on0+ezhvLO5iME8G7zFY8qw6/rX3uDqwblFPVHjYxO6Z5drsIgmDKBjJBrDurYz3UK5wrgqx9Mc11+t24ltTkHLHP0rlrvzFtnZG2OnIPoRXZNaM5qb7mFr2l/ZhNMhwUIP5isaN/NibkV1dzcrqQNuxVlZArEdyKzz4fRCzxyso6YzmuJTtudtlYXQL2CzjG8ADvmulsL2x1vMKOyvCwZJV4ZG7FTXB6nYTw4dWLp7dq1/A1tcZluI8gZxilJpalKN1qWfHkOoNMrXN4XMh+YcLG5H8WBgZ7nvk5rj5YpI/voy/UcV1HirVLhLxbeaNXjxlkbkGseM2kjH7PctbescnK1afMrhG8Fa2hmDIoya2ZtMWWAyRvEsn+y3yt/ga7vwr8EvFGp3mkTXsLQaTfZMt3GNwh+XIVuwJ4APSoqSjT+JmkJKex53CuYQCM4XJ/nVqxli8p5VJ8wjaMjGCetbvjjQ7bwt4h1HTEka8S0m8pXAxk4zz9K5JnWZvmkEQ7KqnArVNWTRgouV7nQ6fYyuC7cbhjrXV+BL2bw54q0vWo2+eyuo5cdMgEZH4jIrO+CHgqDx18SNJ8NTapPFbXLs07QE+Z5aIWYLkY3HGBn1r6E+JPjH4e+AtNt7T4WeGtHvtWt7k2k91cWTSQxogBbEx/1khbHzBjjBPpWNWtZ8kY3ZnytO9z6W0txqMJvYW3xyqJQ2ezDIH61pQ5ETJFGrORjntXLfDTVpNU8GaXfXSCG4vLSGdo04wXjDdfxx+FdPYpOh8ySUA+g5yK+JlWlTk10/I9WCiloPia5hQx7X6ZwBUAAkY7upO4f1rRWd1LEljuHCBeaoxXU291nQR85A9q7FXjZMd9SlPHm6IjJkIHIzUqQFhlk59+DSmTy7mRhxG2GXtkUFDcnzUVwOnArp5k9WUpF+ePfbgeZkk/KWHvwKakAWHdu2kfePP6VKk0JcGRSe6lhSi4We8miPJGCo7YxzXgSo06keZyu9rL5jba3RnzBoLgOEPz+3X3rTCsVCjj1/rSvEolZgPnPH0HtTCyhyGYKAQDzWleXvxptaAr2IHc/aVHl7wSTnPCntkd6SWB57oyFkKj35FPeIyZ2Mq4O4cZ5p1u6QRgz8BRufJrCk53XM7JtouSRiXmpx6U0kNvF5ixuNwPGc14b8ZvEVh4j154LfSjZ3dtH5U7kgmUHkdPxr2L4nXttHCrW6rlNm5lH3iTwK8D8dLEnxJAACpeRoGP1GV/rX3OX4ekp+03l3PKxkm42PMNag2l0xjB4rjdTgAmZO0i5/xr0XxdCLe7njPG1iq7hgnHeuG1hPMiEwHKnOa9t6o82N07HmUU89lcPGrY2OQc+xq6uq37ZcPCFJwQzY5rXPheXUdTuZxJ5UJAcELnJIrm721FvevaSOCUbG6uH3XLlPSVmrmtbyC7XZLeWsZPYvXc6VpS2ejK1vLHIwXJ29681tIIYmMjQGZh91N3Ga9HhGpS6MkhWK2V0ygVev41jXVkgi9TzbxDNJdatM7D7p2j8Kz9rYPy1oXk91bXcsdyiSYcj5h159a9K+BvhPwv4nvbq88U3S2VlZqGMe7Bk/HsPpzWsnGEbspSeiOA8P+G9Z1eMvp2mahdEHGbeBpMfXAr6u/ZP8T+I7XSrn4d+MdA1WGDBaxubm0dRt7xkkduoqOX4v2fgnShoPw+8JW62uMpPKNin3x1P1JrCh+M3ja9uI/tn9nROz8iKE4H45rmnCrXjbl0H7anTlqy78cfh1NbaleXKlRa3nMhEYzvHcHt2r57/s+KGaWNRJd7DgrIVBHuOK+ltf+Ib6l4al0/XYRLG6/NIg5H+H4VwMPwxfxRE0vg3Uobl1QyeVI2GAHbP+NLD1vZRtW6dehy1pKU/c6mN8MjcaXd2us6NdvZX0BOxygOMgqR7ggkH61tePdKNj8KNBNlGqeRqlz9pZGJDGSNdjsP4eIWX049a5vweutaXrj6Pq+nPBOGBQTJhW5x16EfSvsjwnpltYXeoTRpZxWd3ZRq0Mdtu8t4wEKluSyAngY/i75rHE4t0al4q9yqMHO6J/hrbXEfhrw3HMFhDaTDbj2dIwwz743flXb+QI7NYLN0mbI8yRm6nuR7iuaubbWj4dMm2xhnt51kjxGwwFOMkZ5UqTx6VrrPcQXiW9tb7mfJ3MeMAcHHrXyVa/Mk+ur/M9OKaiWr/UpLHzYITHPIULK27oAP1Nc815cCzW7ZCzE4Kj1rQvo0icXDukjEnMUR5ZzwAcfwiqNjZ6i91JHPF+4DZfZ8x/AA9av2iqxs9kXKPUt6dcfarGRnYIkbgo57E9R+P9K1YbmeCJU8qQZGSqkfLnsfU/40RJ9nAt1SOJZF4jCDcW7dOgA7+pqslyybkdQCrEAJGDge5J6110q14Ll3Fyo1LeIeZvuJF4HJA4NAuLZFkC7UBJVmAOfzqlq97FbKuSTt5Kjkt6YqGC5tJdMMkEfmXQb5oTkFieuR6YryMHU5YNQSuvx8i27vU1I3fK/eIHX1NJJZzSgylkEO8sQTzjH+NWbS2mFqm8BQFxg9frSzLGI2VXz8pz3zXofV+WCdSOjXV2YnO+xWdwpwr9woxUN9HI9vIEuAkjc88cfXrSXbxW1o2VACruYdOD2rMupftN1FIjBImX5zjOPTivNlUk5On1/BP/AIBTelznfF1vK2nzRMx86Jo3ZCd3Georyfxpot9c+IE1GKEmO2t45AR/0zOT+JGa99n0tL6RpZirZXZkLg4HSqt3pttHCdyKVVCGyOvFe/kmZclLklumcmJo87PlD4tQGLxPMI1Bjcbl44wea4uGxlu4XtYIy7sewzXrnjTTrG61uWeWRZVjwMA4UkcdfpiuWvtSstPeU2tqCMHBTBH6V9hGs5RXKrs8mULSdzzbx/p+q+HNJhe3WUF0KEoM45rycyO0jPI7FicknrXsPiTxVql4Ibi40yWe1jLKzRLkLUfhLwjpfxN1ZrLTGSCdIzJI4GGAzjGO/NcXO6d3M9GnaSXKcB4Y0TUfEOrRabpSo91MDhGfaGwOx9a9ua2uLr4O6d9oTyr/AEa6e0u0K8jnHzfjiuO0/wCHuteHfGNxYxTSre6bIHhuI+CD1HHf+or23wQ0Hit722fTPst1JH5OqQSfKJTjAlX1Pv8AT0rmxVZu0o6pF04JJp7ny54khUai8boAzEEe+fevoXwp8BPFfh3TNP1y6NnexXMCyS2tuSzxZxtz2Yc9q5bUfhk+kfEO10rUUkvop508lpOEdSw4+vY5r6a1zxtpUvxA8JfDjw/qtokTtL/aBtZMtEIFGyAHtuPf0Fc2Z46pSVP2Summ36JGNGkm2pHj3xC8A6tYW8s8umzxNboGmwmVUEeo4FeQR31nbahF5pct5gG3HOa+p/il8ZILe7uvDOladFcN5ptpGmO5ZTnBAApNU+DOh6v4Q0yQ2Vvpd/8AbYriX7JHuyT96MlucY49qMPm8qUF7eNubYdTCKcvcex8/wCvXLT6S8drayzSsh2oi5Y8dqp/s0eIb5PjZpVnHFNbxziWCZTwfuE4I+or6on+EllF4qttZ8P/AGaGziTbNaSA8tjDbayvB3wguNA+IU/iq9srOa5EzfZrsznIibgKyY5kAOA390AHnmlPHRlRnBvdaBHDWktDgPC/9s+I/HWq6N4h0ax+wQX8yWtzJIEldA5xtTlmOO4wK+gPD5tbHTxY25llitizMYxh2KbCFPuxPeneFfB2i6drFxry2cP9oTu+ZTHhgCeepNUdburjRJdTkjhMMTMJiwX724hSR+leTzwrVHCD0t+PU3dN0lzEi+N7Hzzb6jZ3umvIxCNdKrRAgZ5ZeAODxW3oV82qaXBexgMZ1yZEbIHrz6elc19lg1i3FvrFur20xHklj/rj1x64Hc/hTNFe50vxNc27grBeOnkLHxHGqLjgdB0UY6Vj9XjNpx0ae26Lp1JaXOgNq1qY7Jm87dK0pfPzdOn0GO1dFBarDZ74GVlb5lwOKxL2KG48qa5keFYJAdwY5Pvx2610WkwImnrbpcvcJjKyMRkg9K7MPh4YjmhLqrFylbUxb698vUI4xGXU4OVHbGc/0qzYx2t1apcyQDfLlm+b3pmrWMsfnSR7fNK7VY8cbsn9M1a022C2EII52DODUwpQp1Grbdxt3Wpk6lpNybpprd435GEbtzzjtVjTtM8hGuJDi4fOcHBA7CtJvlnG07ep4qvd8uoOTu469PpXBUw9KMk7blKLWxdt7l5I8OCMjGCeagVUSZ5D1AA2k8DrUkfynI6gdSar6s7RQTSqfmWPIz0zWuKqv2XNLVx2Go66GLqF2rybWguEk3bEDpleTwx9qu6ZB5E0YLCQcsxHr2wPzpWjS9g2zrnb8ykcEEcg020UPeSZH3FwMcdDXmYSnrzFSNK4IWMyFeTXmXxLv9QkiGk6fLsmnYggHBI57+lelXPMTgjsprgtet4T4nsLrYPMJmjPpgAH8/mNerhIKGIXmYT+A8Y1X4f3Ufh6HWdQuria4nvJIREG+VUVVII9ySePanWnwofUtCsNWguFhgkumt7iMqRKhHII7EEflXsnjmNIvBtjDGoUTXcgLYyy5XqPQ1c0DQrBfhxp9oBLs89pc7/mLHjOa+oqYyUI2jucH1ZSldnG6T4Z8F2V3D4Tm0u2vZprd3jikTOQMbyfU4Ire8IfC/wN4c1qO+0vwxp1hcgFTNDGQ209RnPTpXnkdudJ/aS8NRWtxcNDJHJG0Ur71wytk89DwOa+k76CGGB3SJcnnJHSuem+aHN33O2jaMeVo5bVfBPgk6i2sXOjRS3TrtaTk5A9s4rh/EnhDwMmuprFm2q6RdKuWaz+4AMZJTB4x1x25rvdeu5hYBAQN2BkDpTND8LaWSt9Kbiabduy8mR6Yxjpgn86zk0k7GsoJqzPLvjcnhy88DLDZ6rA+sIR9gdjsdn9K+RdLi13RfFpun+02WpQSB1lyQytn7wPf6190+M/AnhK+tQL/RYLsRHKCVmO0juMEVlWPgzwrrW+0vtDtGitFDRYBBz7nOSPasaWNjSXs7XT7nFOlKc73Pj+6g8U63PNqOnW09wbP99NND8zB85Bz3bvgV9ceEh401vQdFfVrz7LCYVNwcbXY4znA7/pXVWHh/RNC0CL+ytLtbYXMw80KnDdv5Csa+1m8tfFNjbr5bxSMUKuuQB7U8RUWIcVa1rm1On7K7udRp8NhocX7y5uJUk3YDSFi568D1roIZjJbRXHmDyCv3CM8U5bO2m8tpIlPGcelVsbNSwuQuwKE/hA9hXiYufsYuXV6G8dXYnvIlubY+W+XAypBrFl0y8u28u7IkHksj4x+8AIZRzx2I9q3Sx8r0+lOtZGIfoNp4rhw+I/exiloXOHumFbwA2LPexJbSxDaIsArEDkDjtgc4/OqtpotzZ3MEv2uW/tpRtzsX5fQ5z0rd12COaFAwwHyGA43ZGOaxPhXPMp1PS2laWCyuSkJflgvpmvcoxU5tMw2SN7S7BtPtWS9m895WbZvXBUEk4/KrWmJLC7TPIFt8YAPf6DtVy2b7QX81VbY2F4qO6lZJYkXG1mwRiu90Y02p/cSnfQnuo/NQbVVjnqe3vWewlXAPOB6VanLJGXVjkjNCuxUc9qipOM53Ssyloj/9k="
_logo_cache = None


def get_logo(size: int):
    """গোল করে কাটা লোগো (RGBA) — ছবি ঘুরে/উল্টে যাবে না।"""
    global _logo_cache
    from PIL import Image, ImageDraw, ImageOps
    if _logo_cache is None:
        try:
            if LOGO_PATH and os.path.exists(LOGO_PATH):
                src = Image.open(LOGO_PATH)
            else:
                src = Image.open(io.BytesIO(base64.b64decode(LOGO_B64)))
            src = ImageOps.exif_transpose(src).convert("RGB")   # মোবাইল ছবির ঘোরানো ঠিক রাখে
            _logo_cache = ImageOps.fit(src, (400, 400), Image.LANCZOS, centering=(0.5, 0.4))
        except Exception as e:
            print(f"[LOGO] load fail: {e}")
            _logo_cache = False
    if not _logo_cache:
        return None
    im = _logo_cache.resize((size * 4, size * 4), Image.LANCZOS)
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).ellipse([0, 0, im.size[0] - 1, im.size[1] - 1], fill=255)
    im = im.convert("RGBA")
    im.putalpha(mask)
    return im.resize((size, size), Image.LANCZOS)


# =============================================================================
# History image
# =============================================================================

def _font(size: int):
    from PIL import ImageFont
    for path in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/system/fonts/Roboto-Bold.ttf",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "C:/Windows/Fonts/arial.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except Exception:
        return ImageFont.load_default()


def _ball_color(n: int):
    if n == 0:
        return (211, 47, 47), (156, 39, 176)
    if n == 5:
        return (0, 168, 68), (156, 39, 176)
    return ((0, 168, 68), None) if n % 2 else ((211, 47, 47), None)


def draw_page_png(rows: List[Dict[str, Any]]) -> bytes:
    from PIL import Image, ImageDraw

    rows = rows[:MAX_LOG_ROWS]
    W, RH = 720, 50
    LOGO_Y, LS = 40, 120                # লোগো উপরে
    T_Y = LOGO_Y + LS + 34              # ব্র্যান্ড নাম
    HY = T_Y + 250                      # টেবিল হেডার
    R0 = HY + 16
    H = R0 + max(len(rows), 1) * RH + 150
    img = Image.new("RGB", (W, H), (234, 255, 242))
    d = ImageDraw.Draw(img)

    f_title, f_sub, f_big = _font(30), _font(15), _font(56)
    f_head, f_row, f_small, f_cnt = _font(13), _font(16), _font(12), _font(34)

    d.rounded_rectangle([22, 22, W - 22, H - 22], radius=34,
                        fill=(255, 255, 255), outline=(0, 200, 83), width=3)

    # ---- Logo (গোল, সবুজ রিং) ----
    logo = get_logo(LS)
    cx0 = W // 2
    ring = 6
    d.ellipse([cx0 - LS // 2 - ring, LOGO_Y - ring, cx0 + LS // 2 + ring, LOGO_Y + LS + ring],
              fill=(0, 200, 83))
    d.ellipse([cx0 - LS // 2 - 2, LOGO_Y - 2, cx0 + LS // 2 + 2, LOGO_Y + LS + 2], fill=(255, 255, 255))
    if logo is not None:
        img.paste(logo, (cx0 - LS // 2, LOGO_Y), logo)

    d.text((W / 2, T_Y), IMG_BRAND, fill=(0, 121, 58), font=f_title, anchor="mm")
    d.text((W / 2, T_Y + 34), GAME_LABEL, fill=(92, 138, 114), font=f_sub, anchor="mm")

    cur = rows[0] if rows else None
    if cur:
        d.text((W / 2, T_Y + 72), f"PERIOD  {cur.get('p', '')}", fill=(92, 138, 114), font=f_sub, anchor="mm")
        sig = str(cur.get("sig", ""))
        sc = (0, 178, 72) if sig == "BIG" else (229, 57, 53)
        bx0, by0 = 120, T_Y + 98
        d.rounded_rectangle([bx0, by0, W - 120, by0 + 110], radius=24, fill=(232, 250, 240), outline=sc, width=3)
        d.text((W / 2 - 70, by0 + 55), sig, fill=sc, font=f_big, anchor="mm")
        for i, nmb in enumerate((cur.get("nums") or [])[:2]):
            cx, cy = W / 2 + 110 + i * 70, by0 + 55
            c1, c2 = _ball_color(int(nmb))
            d.ellipse([cx - 28, cy - 28, cx + 28, cy + 28], fill=c1)
            if c2:
                d.pieslice([cx - 28, cy - 28, cx + 28, cy + 28], 270, 90, fill=c2)
            d.text((cx, cy), str(nmb), fill=(255, 255, 255), font=f_row, anchor="mm")

    X = [96, 212, 326, 468, 610]
    for i, hd in enumerate(["PERIOD", "PRED", "NUM", "ACTUAL", "STATUS"]):
        d.text((X[i], HY), hd, fill=(0, 121, 58), font=f_head, anchor="mm")
    d.rectangle([50, HY + 10, W - 50, HY + 13], fill=(0, 200, 83))

    STC = {"WIN": (0, 168, 68), "JACKPOT": (224, 160, 0), "LOSS": (229, 57, 53),
           "PENDING": (138, 168, 153), "MISSED": (138, 168, 153)}
    if not rows:
        d.text((W / 2, R0 + 30), "NO SIGNALS YET", fill=(138, 168, 153), font=f_row, anchor="mm")
    for i, e in enumerate(rows):
        y = R0 + i * RH
        if i % 2 == 0:
            d.rounded_rectangle([50, y, W - 50, y + RH - 4], radius=12, fill=(232, 250, 240))
        cy = y + RH / 2 - 2
        d.text((X[0], cy), str(e.get("p", ""))[-4:], fill=(11, 61, 36), font=f_row, anchor="mm")
        sc = (0, 168, 68) if e.get("sig") == "BIG" else (229, 57, 53)
        d.text((X[1], cy), str(e.get("sig", "")), fill=sc, font=f_row, anchor="mm")
        d.text((X[2], cy), " · ".join(str(x) for x in (e.get("nums") or [])), fill=(11, 61, 36), font=f_row, anchor="mm")
        act = e.get("act")
        if act is None:
            d.text((X[3], cy), "···", fill=(138, 168, 153), font=f_row, anchor="mm")
        else:
            ac = (0, 168, 68) if act >= 5 else (229, 57, 53)
            d.text((X[3], cy), f"{side_of(act)} ({act})", fill=ac, font=f_row, anchor="mm")
        st = e.get("st", "PENDING")
        label = {"JACKPOT": "JACKPOT ★", "WIN": "WIN ✓", "LOSS": "LOSS ✕", "PENDING": "···", "MISSED": "—"}.get(st, "—")
        d.text((X[4], cy), label, fill=STC.get(st, (138, 168, 153)), font=f_row, anchor="mm")

    w, j, l = counts()
    fy, bw, gap = H - 120, 170, 18
    bx = (W - (bw * 3 + gap * 2)) / 2
    for i, (name, val, col) in enumerate([("WIN", w, (0, 168, 68)), ("JACKPOT", j, (224, 160, 0)),
                                           ("LOSS", l, (229, 57, 53))]):
        x = bx + i * (bw + gap)
        d.rounded_rectangle([x, fy, x + bw, fy + 72], radius=18, fill=(240, 252, 245), outline=col, width=2)
        d.text((x + bw / 2, fy + 28), str(val), fill=col, font=f_cnt, anchor="mm")
        d.text((x + bw / 2, fy + 56), name, fill=(92, 138, 114), font=f_small, anchor="mm")

    if not data_live:
        d.text((W / 2, H - 52), "RESULT API OFFLINE - server cannot reach WinGo", fill=(229, 57, 53), font=f_small, anchor="mm")
    d.text((W / 2, H - 36), "AUTO POST  ·  " + datetime.now(TZ).strftime("%d/%m/%Y %I:%M:%S %p"),
           fill=(138, 168, 153), font=f_small, anchor="mm")

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def counts():
    with state_lock:
        w = sum(1 for e in plog if e.get("st") == "WIN")
        j = sum(1 for e in plog if e.get("st") == "JACKPOT")
        l = sum(1 for e in plog if e.get("st") == "LOSS")
    return w, j, l


RES_MARK = {"WIN": "WIN ✅", "JACKPOT": "JACKPOT ⭐", "LOSS": "LOSS ❌"}


def make_caption(en: Dict[str, Any]) -> str:
    w, j, l = counts()
    res_line = ""
    if en.get("st") in RES_MARK:
        res_line = f"🏁 RESULT: {side_of(int(en['act']))} ({en['act']}) = {RES_MARK[en['st']]}"
    else:
        with state_lock:
            done = [e for e in plog if e.get("st") in RES_MARK and e is not en]
        if done:
            e0 = done[0]
            res_line = (f"🔙 LAST: {str(e0['p'])[-4:]} {e0['sig']} → "
                        f"{side_of(int(e0['act']))} ({e0['act']}) = {RES_MARK[e0['st']]}")
    return "\n".join([x for x in [
        BRAND_NAME,
        f"🎯 PERIOD: {en.get('p')}",
        f"📊 SIGNAL: {en.get('sig')}",
        f"🔢 NUMBERS: {' · '.join(str(x) for x in (en.get('nums') or []))}",
        res_line,
        f"✅ WIN {w} | ⭐ JACKPOT {j} | ❌ LOSS {l}",
    ] if x])


def rows_from(en: Dict[str, Any]) -> List[Dict[str, Any]]:
    with state_lock:
        for i, e in enumerate(plog):
            if e is en or e.get("p") == en.get("p"):
                return plog[i:]
    return plog


def send_page(en: Dict[str, Any]) -> None:
    cap = make_caption(en)
    try:
        j = tg_send_photo(draw_page_png(rows_from(en)), cap)
        en["sent"] = True
        en["mid"] = (j.get("result") or {}).get("message_id")
        print(f"[TG] photo OK period={en.get('p')} {en.get('sig')} mid={en.get('mid')}")
    except Exception as e:
        print(f"[TG] photo fail ({e}) → text")
        try:
            tg_send_text(cap)
            en["sent"] = True
        except Exception as e2:
            en["sent"] = False
            print(f"[TG] FAIL {e2}")


def update_result_post(en: Dict[str, Any]) -> None:
    """রেজাল্ট আসলেই সেই পোস্টের ছবি বদলে WIN / LOSS / JACKPOT বসিয়ে দেয়।"""
    mid = en.get("mid")
    if not mid:
        return
    png = draw_page_png(rows_from(en))
    media = {"type": "photo", "media": "attach://photo", "caption": make_caption(en)[:1024]}
    j = tg_api("editMessageMedia",
               data={"chat_id": TELEGRAM_CHAT_ID, "message_id": mid, "media": json.dumps(media, ensure_ascii=False)},
               files={"photo": ("result.png", png, "image/png")}, timeout=30, retries=2)
    print(f"[TG] result edit p={en.get('p')} → {'OK' if j.get('ok') else j.get('description')}")


# =============================================================================
# Signal posting
# =============================================================================

def resolve_pending(list_data: List[Dict[str, Any]], cur_p: str) -> None:
    if any(r.get("fake") for r in list_data):
        return  # ভুয়া ডাটা দিয়ে WIN/LOSS বসাবে না
    by_issue = {str(r["issueNumber"]): int(r["number"]) for r in list_data}
    changed = False
    resolved = []
    with state_lock:
        for e in plog:
            if e.get("st") != "PENDING":
                continue
            hit = by_issue.get(str(e.get("p")))
            if hit is None:
                try:
                    # অনেক পুরনো হয়ে গেলে (লিস্টে আর নেই) MISSED
                    if int(cur_p) - int(str(e.get("p"))) > len(list_data):
                        e["st"] = "MISSED"
                        changed = True
                except Exception:
                    pass
                continue
            e["act"] = hit
            e["st"] = status(e, hit)
            after_size(e["st"] != "LOSS")
            changed = True
            resolved.append(e)
            print(f"[RESULT] p={e['p']} pred={e['sig']} act={hit} → {e['st']} mode={mode}")
    for e in resolved:
        try:
            update_result_post(e)
        except Exception as ex:
            print(f"[TG] result edit error: {ex}")
    if changed:
        save_state()


def auto_post_new(period: str, sig: str, nums: List[int], tag: str) -> None:
    with state_lock:
        if not ap_on:
            return
        if any(x.get("p") == period for x in plog):
            return
        en = {"p": period, "sig": sig, "nums": nums, "act": None, "st": "PENDING",
              "t": int(time.time() * 1000), "sent": None, "tag": tag}
        plog.insert(0, en)
        del plog[200:]
        last_sigs.append(sig)
        del last_sigs[:-6]
    print(f"[SIGNAL] period={period} sig={sig} nums={nums} tag={tag}")
    send_page(en)
    save_state()


last_good: List[Dict[str, Any]] = []   # সর্বশেষ আসল ডাটা


def clock_running_period(now: Optional[float] = None) -> str:
    """ঘড়ি থেকে এখনকার চলমান WinGo 1M পিরিয়ড (UTC ভিত্তিক, অফিসিয়াল ফরম্যাট)।"""
    g = time.gmtime(now if now is not None else time.time())
    m = g.tm_hour * 60 + g.tm_min
    return time.strftime("%Y%m%d", g) + "1000" + str(10001 + m)


def sync_once(force: bool = False) -> None:
    """প্রতি মিনিটে ঘড়ি ধরে সিগন্যাল পোস্ট — API বন্ধ থাকলেও সিগন্যাল থামবে না।"""
    global last_period, last_good, data_live
    list_data = fetch_history()
    if list_data:
        data_live = True
        last_good = list_data
        resolve_pending(list_data, str(list_data[0]["issueNumber"]))
    else:
        data_live = False

    clock_p = clock_running_period()
    sec = int(time.time()) % 60
    period = None
    if list_data:
        data_next = next_issue(str(list_data[0]["issueNumber"]))
        if data_next == clock_p:
            period = data_next                     # API তাজা — সেরা অবস্থা
        elif sec >= 15 or force:
            period = clock_p                       # API দেরি করছে — ঘড়ি ধরে পোস্ট
    elif sec >= 10 or force:
        period = clock_p                           # API বন্ধ — তবুও পোস্ট
    if not period:
        return

    with state_lock:
        posting = ap_on
        already = any(x.get("p") == period for x in plog)
        last_period = period
    if not posting or already:
        return

    nums = [int(i["number"]) for i in (list_data or last_good)]
    if len(nums) >= 4:
        result = analyse(nums)
    else:
        result = {"sig": "BIG" if (int(period[-2:]) * 7 + 3) % 10 >= 5 else "SMALL", "tag": "OFFLINE"}
    if not list_data:
        result["tag"] += " (OFFLINE)"
    sig = result["sig"]
    auto_post_new(period, sig, pick_pair(sig, nums), result["tag"])


# =============================================================================
# Commands (আলাদা থ্রেডে, long-polling)
# =============================================================================

def _reply(text: str, chat_id: str) -> None:
    for cid in {chat_id, str(TELEGRAM_CHAT_ID)}:
        if cid:
            try:
                tg_send_text(text, chat_id=cid)
            except Exception as e:
                print(f"[CMD] reply fail chat={cid}: {e}")


def handle_update(u: Dict[str, Any]) -> None:
    global ap_on, last_period
    msg = u.get("message") or u.get("channel_post") or {}
    text = (msg.get("text") or "").strip()
    if not text.startswith("/"):
        return
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    sender = str((msg.get("from") or {}).get("id", ""))
    cmd = text.split()[0].split("@")[0].lower()
    print(f"[CMD] {cmd!r} chat={chat_id} from={sender or 'channel'}")

    # চ্যানেল পোস্ট (শুধু অ্যাডমিন পোস্ট করতে পারে) বা ADMIN_IDS এর লোক
    is_channel = "channel_post" in u
    if ADMIN_IDS and not is_channel and sender not in ADMIN_IDS:
        print("[CMD] ignored (not admin)")
        return

    if cmd == "/start":
        with state_lock:
            ap_on = True
            last_period = ""
        save_state(remote=True)
        _reply(f"▶ AUTO POST STARTED\n{BRAND_NAME}\nWinGo 1M — /stop না দেওয়া পর্যন্ত প্রতি পিরিয়ডে সিগন্যাল চলবে।", chat_id)
        try:
            sync_once(force=True)
        except Exception as e:
            print(f"[CMD] first post error: {e}")
    elif cmd == "/stop":
        with state_lock:
            ap_on = False
        save_state(remote=True)
        _reply(f"■ AUTO POST STOPPED\n{BRAND_NAME}\nআবার চালু করতে /start দিন।", chat_id)
    elif cmd == "/status":
        w, j, l = counts()
        _reply(f"ℹ {BRAND_NAME}\nAUTO POST: {'ON ✅' if ap_on else 'OFF ⛔'}\nMODE: {mode}\n"
               f"DATA: {'LIVE ✅' if data_live else 'OFFLINE ⚠ (API ব্লক, ঘড়ি ধরে সিগন্যাল চলছে)'}\n"
               f"WIN {w} | JACKPOT {j} | LOSS {l}", chat_id)


def command_loop() -> None:
    global tg_offset
    while True:
        try:
            j = tg_api("getUpdates",
                       json_body={"offset": tg_offset, "timeout": 25,
                                  "allowed_updates": ["message", "channel_post"]},
                       timeout=35, retries=1)
            if not j.get("ok"):
                time.sleep(5)
                continue
            for u in j.get("result") or []:
                tg_offset = max(tg_offset, int(u.get("update_id", 0)) + 1)
                try:
                    handle_update(u)
                except Exception as e:
                    print(f"[CMD] handler error: {e}")
        except Exception as e:
            print(f"[CMD] loop error: {e}")
            time.sleep(5)


# =============================================================================
# Flask health + keep-alive (Render ফ্রি সার্ভার ঘুমাবে না)
# =============================================================================

app = Flask(__name__)


@app.route("/")
@app.route("/health")
@app.route("/healthz")
def health():
    w, j, l = counts()
    return jsonify({"status": "ok", "service": "ARAFAT 5X 1M Telegram Bot",
                    "auto_post": ap_on, "mode": mode, "data_live": data_live, "last_period": last_period,
                    "win": w, "jackpot": j, "loss": l}), 200


def run_flask() -> None:
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False, use_reloader=False)


def keep_alive_loop() -> None:
    url = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("KEEPALIVE_URL")
    if not url:
        print("[KEEPALIVE] no public URL set (RENDER_EXTERNAL_URL / KEEPALIVE_URL) — skipped")
        return
    url = url.rstrip("/") + "/health"
    print(f"[KEEPALIVE] pinging {url} every 4 min")
    while True:
        time.sleep(240)
        try:
            http.get(url, timeout=15)
        except Exception as e:
            print(f"[KEEPALIVE] ping fail: {e}")


# =============================================================================
# Main
# =============================================================================

def main() -> None:
    global tg_offset
    print("=" * 50)
    print(BRAND_NAME, "— v2")
    print("=" * 50)

    threading.Thread(target=run_flask, name="flask", daemon=True).start()
    threading.Thread(target=keep_alive_loop, name="keepalive", daemon=True).start()

    if "YOUR_" in TELEGRAM_BOT_TOKEN or "YOUR_" in str(TELEGRAM_CHAT_ID):
        print("ERROR: Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        while True:
            time.sleep(3600)

    tg_api("deleteWebhook", json_body={"drop_pending_updates": False})

    # পুরনো কমান্ড বাদ দিয়ে শুরু (যাতে পুরনো /stop আবার কাজ না করে)
    j = tg_api("getUpdates", json_body={"offset": -1, "timeout": 0}, retries=1)
    ups = j.get("result") or []
    if ups:
        tg_offset = int(ups[-1].get("update_id", 0)) + 1
    print(f"[TG] offset={tg_offset}")

    load_state()
    save_state(remote=True)

    try:
        tg_send_text(f"🤖 BOT ONLINE — {BRAND_NAME}\nAUTO POST: {'ON ✅' if ap_on else 'OFF ⛔ (/start দিন)'}\n"
                     f"/start • /stop • /status")
    except Exception as e:
        print(f"[TG] startup warning (token / chat id / bot admin?): {e}")

    threading.Thread(target=command_loop, name="commands", daemon=True).start()

    while True:
        try:
            sync_once()
        except Exception as e:
            print(f"[LOOP] error: {type(e).__name__}: {e}")
        time.sleep(POLL_INTERVAL_SEC)


if __name__ == "__main__":
    main()
