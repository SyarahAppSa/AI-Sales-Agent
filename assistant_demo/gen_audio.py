"""يولّد ملفات الصوت لبنك الإجابات عبر ElevenLabs. يعيد توليد ما تغيّر نصه أو صوته فقط.

python gen_audio.py [voice_id]   — المفتاح من ELEVENLABS_API_KEY (أو يضيفه الوكيل الشبكي).
"""
import hashlib
import json
import os
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
OUT = HERE / "static" / "audio"
VOICE = sys.argv[1] if len(sys.argv) > 1 else "nhJWWCFdNdusuVUT3x19"  # Yousef — سعودي، من مكتبة ElevenLabs
MODEL = "eleven_multilingual_v2"


def main():
    bank = json.loads((HERE / "bank.json").read_text(encoding="utf-8"))
    todo = {x["id"]: x["s"] for x in bank["items"]} | {f"sys_{k}": v["s"] for k, v in bank["system"].items()}
    mf = OUT / "manifest.json"
    old = json.loads(mf.read_text()) if mf.exists() else {}
    new = {k: hashlib.sha256(f"{VOICE}|{MODEL}|{t}".encode()).hexdigest()[:12] for k, t in todo.items()}
    for f in OUT.glob("*.mp3"):
        if f.stem not in todo:
            f.unlink()

    def one(k):
        if old.get(k) == new[k] and (OUT / f"{k}.mp3").exists():
            return 0
        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{VOICE}?output_format=mp3_44100_64",
            data=json.dumps({"text": todo[k], "model_id": MODEL, "language_code": "ar"}).encode(),
            headers={"Content-Type": "application/json", "xi-api-key": os.environ.get("ELEVENLABS_API_KEY", "proxy")})
        data = urllib.request.urlopen(req, timeout=60).read()
        assert len(data) > 5000, k
        (OUT / f"{k}.mp3").write_bytes(data)
        return len(todo[k])

    with ThreadPoolExecutor(3) as ex:
        used = sum(ex.map(one, todo))
    mf.write_text(json.dumps(new, indent=0))
    print(f"{len(todo)} ملفًا، {used} حرفًا مولّدًا")


if __name__ == "__main__":
    main()
