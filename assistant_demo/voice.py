"""الصوت: ملفات البنك الجاهزة أولًا، ثم مقاطع داريجات المحفوظة في قاعدة البيانات لأي إجابة تغيّرت أو أضيفت."""
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
from collections import OrderedDict

import httpx

import brain
from db import HERE, S, Clip

log = logging.getLogger("assistant")
API = "https://tts.darijat.com"
KEY = os.environ.get("DARIJAT_API_KEY", "").strip()
if KEY == "PASTE_KEY_HERE":
    KEY = ""
VOICES = {v["id"]: v["name"] for v in json.loads((HERE / "voices.json").read_text(encoding="utf-8"))}
MANIFEST = {v: json.loads((HERE / "static/audio" / v / "manifest.json").read_text()) for v in VOICES}
SPOKEN: OrderedDict[str, list] = OrderedDict()  # لا يُنطق إلا ما كتبه الخادم نفسه
locks: OrderedDict[str, asyncio.Lock] = OrderedDict()


async def clip(voice, text):
    """مقطع صوتي للنص، من الحفظ أو من داريجات. يرجع None عند التعذر ليقرأ المتصفح."""
    text = brain.pronounce(text)
    h = hashlib.sha256(f"{VOICES[voice]}|{text}".encode()).hexdigest()
    lock = locks.setdefault(h, asyncio.Lock())
    while len(locks) > 500:
        locks.popitem(last=False)
    async with lock:
        with S() as s:
            c = s.get(Clip, h)
            if c:
                return c.data
        if not KEY:
            return None
        try:
            async with httpx.AsyncClient(timeout=25) as x:
                for n in range(2):  # أعطال داريجات اللحظية تزول بإعادة واحدة
                    r = await x.post(f"{API}/api/v2/external/generate-audio", headers={"Authorization": f"Bearer {KEY}", "Accept": "application/json"},
                                     json={"text": text, "voice_name": VOICES[voice], "speed": 1.0})
                    if n or (r.status_code != 429 and r.status_code < 500):
                        break
                    await asyncio.sleep(1.5)
                r.raise_for_status()
                url = r.json()["audio_url"]
                if not url.startswith(API + "/"):
                    raise ValueError("audio host")
                a = await x.get(url)
                a.raise_for_status()
        except (httpx.HTTPError, ValueError, KeyError) as e:
            log.warning("darijat %s %s", type(e).__name__, getattr(getattr(e, "response", None), "status_code", ""))
            return None
        with S() as s:
            s.merge(Clip(hash=h, data=a.content))
            s.commit()
        return a.content


def static_file(voice, id, spoken):
    """ملف جاهز إذا كان نصه هو نفس النص الحالي."""
    h = hashlib.sha256(f"{VOICES[voice]}|{spoken}".encode()).hexdigest()[:12]
    p = HERE / "static/audio" / voice / f"{id}.mp3"
    return p if MANIFEST[voice].get(id) == h and p.exists() else None


def spoken_text(id):
    if id.startswith("sys_"):
        x = brain.SYSTEM_LINES.get(id[4:])
        return x and x["s"]
    x = brain.live.items.get(id)
    return x and x["s"]


def split(text):
    """جملة أولى قصيرة تُنطق فورًا، ثم الباقي."""
    m = re.match(r"(.{25,140}?[.؟!،])\s+(.{15,})$", text, re.S)
    return [m[1], m[2]] if m else [text]


def register(text):
    if not KEY:
        return None, 0
    t = secrets.token_urlsafe(12)
    SPOKEN[t] = split(text[:700])
    while len(SPOKEN) > 300:
        SPOKEN.popitem(last=False)
    return t, len(SPOKEN[t])
