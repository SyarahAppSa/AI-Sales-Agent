"""خادم منصة مفتاح من سيارة آب: صفحة العميل، وواتساب، ولوحة التحكم، والوكلاء."""
import asyncio
import hashlib
import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import select

import agents
import brain
import chat
import console
import db
import voice
import whatsapp
from db import HERE, Conv, Msg, S

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
CATS, lines = db.init()
brain.SYSTEM_LINES.update(lines)
console.CATS[:] = CATS
brain.reload()
whatsapp.load()


@asynccontextmanager
async def life(app):
    t = asyncio.create_task(agents.loop())
    whatsapp.replay()
    yield
    t.cancel()
    if whatsapp.bg:
        await asyncio.wait(set(whatsapp.bg), timeout=20)  # ينهي الردود الجارية قبل الإغلاق


app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=life)
app.include_router(console.api)


class Limit:
    """يعدّ بايتات الطلب فعليًا، لأن الطلب المجزأ لا يصرّح بحجمه."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        n = 0

        async def rec():
            nonlocal n
            m = await receive()
            n += len(m.get("body", b""))
            if n > 1_000_000:
                raise HTTPException(413, "الطلب كبير")
            return m
        await self.app(scope, rec, send)


app.add_middleware(Limit)


@app.exception_handler(HTTPException)
async def on_http(req, e):
    return JSONResponse({"error": e.detail}, e.status_code)


@app.exception_handler(RequestValidationError)
async def on_invalid(req, e):
    names = {"token": "رمز الوصول الدائم: انسخه كاملًا بلا مسافات", "phone_id": "معرّف رقم الهاتف: أرقام فقط من صفحة API Setup، وليس رقم الجوال", "waba_id": "معرّف حساب واتساب للأعمال: أرقام فقط",
             "app_id": "معرّف التطبيق: أرقام فقط", "app_secret": "سر التطبيق: 32 حرفًا ورقمًا من App settings ثم Basic", "pin": "رمز PIN: ستة أرقام بالضبط", "email": "البريد الإلكتروني غير صحيح", "name": "الاسم قصير",
             "phone": "رقم الجوال غير صحيح، مثاله 05XXXXXXXX", "retention_days": "مدة الحفظ من 1 إلى 730 يومًا", "agent_daily_usd": "حد الصرف من 0 إلى 500 دولار", "widget_sites": "اكتب كل موقع كاملًا مثل https://example.com"}
    if req.url.path.startswith("/console") and (bad := list(dict.fromkeys(names[k] for x in e.errors() for k in map(str, x["loc"]) if k in names))):
        return JSONResponse({"error": "، ".join(bad)}, 422)
    long = any("too_long" in x["type"] for x in e.errors())
    short = any("password" in x["loc"] for x in e.errors())
    return JSONResponse({"error": "كلمة المرور 10 أحرف على الأقل" if short else "النص أطول من المسموح" if long else "تأكد من تعبئة الحقول بشكل صحيح"}, 422)


@app.middleware("http")
async def headers(req: Request, call_next):
    if int(req.headers.get("content-length") or 0) > 1_000_000:
        return JSONResponse({"error": "الطلب كبير"}, 413)
    r = await call_next(req)
    r.headers["X-Robots-Tag"] = "noindex, nofollow"
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "no-referrer"
    if req.url.path == "/":  # صفحة العميل فقط تُضمَّن، وفي مواقع الشركة المحددة من الإعدادات
        r.headers["Content-Security-Policy"] = "frame-ancestors 'self' " + db.setting("widget_sites")
    else:
        r.headers["X-Frame-Options"] = "DENY"
    if req.url.path.startswith("/console"):
        r.headers["Cache-Control"] = "no-store"
        r.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    return r


allow, hits = chat.allow, chat.hits
SID = Field(pattern=r"^[A-Za-z0-9_-]{20,60}$")


class Ask(BaseModel):
    text: str = Field(min_length=1, max_length=400)
    sid: str = SID
    mode: str = Field("chat", pattern="^(chat|call)$")
    voice: str = Field("turki", max_length=20)
    name: str = Field("", max_length=60)
    email: str = Field("", max_length=200)
    phone: str = Field("", max_length=30)


def key(sid):
    return "w:" + hashlib.sha256(sid.encode()).hexdigest()[:60]


@app.post("/api/ask")
async def ask(b: Ask, req: Request):
    if not allow(console.ip(req), 20):
        return JSONResponse({"error": "أسئلة كثيرة خلال دقيقة، انتظر قليلًا ثم أكمل."}, 429)
    if not b.text.strip():
        return JSONResponse({"error": "اكتب سؤالك"}, 422)
    cid = chat.open_conv(key(b.sid), "voice" if b.mode == "call" else "web", name=b.name, email=b.email, phone=b.phone)
    r, mid = await chat.handle(cid, b.text.strip())
    if not r:
        return {"human": True}
    speak, parts = voice.register(r["text"]) if not r["audio"] and r["lang"] == "ar" else (None, 0)
    if speak and b.mode == "call" and b.voice in voice.VOICES:  # يبدأ توليد الجملة الأولى قبل أن يطلبها المتصفح
        for t in voice.SPOKEN[speak]:
            x = asyncio.create_task(voice.clip(b.voice, t))
            whatsapp.bg.add(x)
            x.add_done_callback(whatsapp.bg.discard)
    return {"id": mid, "text": r["text"], "audio": r["audio"], "next": r["next"], "end": r.get("end", False), "speak": speak, "parts": parts,
            "wait": r["kind"] == "human", "engine": r["engine"], "lang": r["lang"], "updated": brain.live.dates.get(r["id"])}


SidHeader = Header(alias="X-Sid", pattern=r"^[A-Za-z0-9_-]{20,60}$")  # في الترويسة لا في الرابط، حتى لا يظهر في السجلات


@app.get("/api/history")
def history(req: Request, sid: str = SidHeader):
    """محادثة الزائر نفسه ليكملها بعد إغلاق الصفحة."""
    if not allow("h:" + console.ip(req), 30):
        return JSONResponse({"error": "انتظر قليلًا"}, 429)
    with S() as s:
        c = s.scalar(select(Conv).where(Conv.key == key(sid)))
        if not c:
            return {"status": "bot", "msgs": []}
        ms = s.scalars(select(Msg).where(Msg.conv_id == c.id, Msg.role != "system").order_by(Msg.id.desc()).limit(60)).all()[::-1]
        return {"status": c.status, "msgs": [{"id": m.id, "role": m.role, "text": m.text, "by": m.author} for m in ms]}


@app.get("/api/updates")
def updates(req: Request, after: int = 0, sid: str = SidHeader):
    """ردود الموظف للمحادثة المفتوحة في الموقع."""
    if not allow("u:" + key(sid), 60) or not allow("up:" + console.ip(req), 600):
        return JSONResponse({"error": "انتظر قليلًا"}, 429)
    with S() as s:
        c = s.scalar(select(Conv).where(Conv.key == key(sid)))
        if not c:
            return {"status": "bot", "msgs": []}
        ms = s.scalars(select(Msg).where(Msg.conv_id == c.id, Msg.role == "human", Msg.id > after).order_by(Msg.id)).all()
        return {"status": c.status, "msgs": [{"id": m.id, "text": m.text, "by": m.author} for m in ms]}


class Rate(BaseModel):
    sid: str = SID
    id: int
    value: int | None = Field(None, ge=0, le=1)


@app.post("/api/rate")
def rate(b: Rate, req: Request):
    if not allow("r:" + console.ip(req), 30):
        return JSONResponse({"error": "انتظر قليلًا"}, 429)
    with S() as s:
        m = s.scalar(select(Msg).join(Conv, Conv.id == Msg.conv_id).where(Msg.id == b.id, Msg.role == "bot", Conv.key == key(b.sid)))
        if m:
            m.rating = b.value
            s.commit()
    return {"ok": True}


AUDIO = {"Cache-Control": "public, max-age=604800"}


@app.get("/audio/{v}/{id}.mp3")
async def bank_audio(v: str, id: str, req: Request):
    t = v in voice.VOICES and voice.spoken_text(id)
    if not t:
        return JSONResponse({"error": "غير متاح"}, 404)
    f = voice.static_file(v, id, t)
    if f:
        return FileResponse(f, media_type="audio/mpeg", headers=AUDIO)
    if not allow("a:" + console.ip(req), 30):
        return JSONResponse({"error": "انتظر قليلًا"}, 429)
    d = await voice.clip(v, t)
    return Response(d, media_type="audio/mpeg", headers=AUDIO) if d else JSONResponse({"error": "تعذر النطق"}, 502)


@app.get("/api/speak/{token}/{n}")
async def speak(token: str, n: int, v: str):
    p = voice.SPOKEN.get(token)
    if not p or v not in voice.VOICES or not 0 <= n < len(p):
        return JSONResponse({"error": "غير متاح"}, 404)
    d = await voice.clip(v, p[n])
    return Response(d, media_type="audio/mpeg") if d else JSONResponse({"error": "تعذر النطق"}, 502)


@app.get("/api/bank")
def bank():
    b = brain.live
    return {"rev": b.rev, "keep": db.setting("retention_days"), "categories": CATS, "voices": [{"id": k, "name": n} for k, n in voice.VOICES.items()],
            "greet": brain.SYSTEM_LINES["greet"]["a"], "again": brain.SYSTEM_LINES["again"]["a"],
            "items": [{k: x[k] for k in ("id", "cat", "q", "a", "next")} for x in b.items.values()]}


@app.get("/webhooks/whatsapp")
def wa_verify(req: Request):
    q = req.query_params
    if whatsapp.E["WA_VERIFY_TOKEN"] and q.get("hub.mode") == "subscribe" and hmac.compare_digest(q.get("hub.verify_token", "").encode(), whatsapp.E["WA_VERIFY_TOKEN"].encode()):
        return PlainTextResponse(q.get("hub.challenge", ""))
    return PlainTextResponse("forbidden", 403)


@app.post("/webhooks/whatsapp")
async def wa_hook(req: Request):
    raw = await req.body()
    if not whatsapp.signed(raw, req.headers.get("x-hub-signature-256")):
        return PlainTextResponse("forbidden", 403)
    whatsapp.accept(raw)
    return {"ok": True}


@app.get("/healthz")
def healthz():
    with S() as s:
        s.scalar(select(1))
    return {"ok": True, "ai": bool(brain.client), "tts": bool(voice.KEY), "whatsapp": whatsapp.ready(), "items": len(brain.live.items), "rev": brain.live.rev, "agents": agents.alive()}


app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.get("/")
def home():
    return FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/widget.js")
def widget():
    return FileResponse(HERE / "static" / "widget.js", media_type="text/javascript", headers={"Cache-Control": "public, max-age=300", "Cross-Origin-Resource-Policy": "cross-origin"})


@app.get("/console")
def console_page():
    return FileResponse(HERE / "static" / "console.html")
