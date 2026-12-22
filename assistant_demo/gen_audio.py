"""يولّد صوت بنك الإجابات من داريجات TTS (الجيل الثاني) لكل صوت في voices.json، ويعيد ما تغيّر نصه فقط.

python gen_audio.py [معرّف الصوت ...]  — المفتاح من DARIJAT_API_KEY. الحد 10 طلبات في الدقيقة، ويحتاج ffmpeg.
"""
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).parent
API = "https://tts.darijat.com/api/v2/external/generate-audio"
KEY = os.environ.get("DARIJAT_API_KEY", "proxy-injected")


def fetch(text, voice):
    body = json.dumps({"text": text, "voice_name": voice, "speed": 1.0}).encode()
    for _ in range(6):
        try:
            req = urllib.request.Request(API, data=body, headers={
                "Authorization": f"Bearer {KEY}", "Content-Type": "application/json", "Accept": "application/json"})
            d = json.load(urllib.request.urlopen(req, timeout=60))
            url = d["audio_url"]
            assert d["success"] and url.startswith("https://tts.darijat.com/")
            return urllib.request.urlopen(url, timeout=60).read()
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:
                raise
            time.sleep(int(e.headers.get("Retry-After") or 20))
        except urllib.error.URLError:
            time.sleep(5)
    raise SystemExit("تعذر التوليد بعد عدة محاولات")


def main():
    bank = json.loads((HERE / "bank.json").read_text(encoding="utf-8"))
    todo = {f"sys_{k}": v["s"] for k, v in bank["system"].items()} | {x["id"]: x["s"] for x in bank["items"]}
    for v in json.loads((HERE / "voices.json").read_text(encoding="utf-8")):
        if sys.argv[1:] and v["id"] not in sys.argv[1:]:
            continue
        out = HERE / "static" / "audio" / v["id"]
        out.mkdir(parents=True, exist_ok=True)
        mf = out / "manifest.json"
        done = json.loads(mf.read_text()) if mf.exists() else {}
        for k, t in todo.items():
            h = hashlib.sha256(f"{v['name']}|{t}".encode()).hexdigest()[:12]
            if done.get(k) == h and (out / f"{k}.mp3").exists():
                continue
            t0 = time.time()
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", "pipe:0", "-ac", "1", "-b:a", "64k", str(out / f"{k}.mp3")],
                           input=fetch(t, v["name"]), check=True)
            done[k] = h
            mf.write_text(json.dumps(done, indent=0))
            time.sleep(max(0, 6.2 - (time.time() - t0)))
        print(v["name"], len(done), flush=True)


if __name__ == "__main__":
    main()
