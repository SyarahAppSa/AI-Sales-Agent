"""قناة واتساب عبر واجهة Meta الرسمية (Cloud API).

كل رد رسالة واحدة: المجاني 1000 رسالة خدمة شهريًا لكل رقم منذ أكتوبر 2026. والعميل يُعرف بمعرّف واتساب الخاص بالنشاط
(user_id) لأن رقمه قد لا يصل إذا كان يستخدم اسم مستخدم.
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
from datetime import timedelta

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import delete, func, select

import agents
import brain
import chat
from db import RIYADH, SIM, Conv, Hook, Msg, S, now, set_setting, setting

log = logging.getLogger("assistant")
KEYS = ("WA_TOKEN", "WA_PHONE_ID", "WA_APP_SECRET", "WA_VERIFY_TOKEN")
E = {k: os.environ.get(k, "").strip() for k in KEYS}
VAULT = os.environ.get("DATA_KEY", "").strip()  # يشفّر مفاتيح الربط قبل حفظها في قاعدة البيانات
API = os.environ.get("WA_API_BASE", "https://graph.facebook.com") + "/" + os.environ.get("WA_API_VERSION", "v27.0")
bg: set = set()


def load():
    """المفاتيح المحفوظة من اللوحة تسبق متغيرات الخادم."""
    raw = setting("wa_vault")
    if raw and VAULT:
        try:
            E.update(json.loads(Fernet(VAULT.encode()).decrypt(raw.encode())))
        except (InvalidToken, ValueError):
            log.error("whatsapp vault unreadable")


class StepError(Exception):
    def __init__(self, done, step, msg):
        self.done, self.step, self.msg = done, step, msg


async def connect(token, phone_id, waba_id, app_id, app_secret, pin, callback):
    """يفحص المفاتيح عند Meta ويضبط الاستقبال كاملًا. أي خطوة تفشل تعيد الإعداد السابق."""
    if not VAULT:
        raise StepError([], "الحفظ", "مفتاح التشفير DATA_KEY غير مضبوط على الخادم")
    old, done, step = dict(E), [], ""
    auth = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(timeout=30) as c:
        async def call(m, path, **k):
            r = await c.request(m, f"{API}/{path}", **k)
            d = r.json() if r.content else {}
            if r.status_code >= 400:
                e = d.get("error", {})
                raise RuntimeError(f"{e.get('error_user_msg') or e.get('message') or r.status_code}"[:250])
            return d
        try:
            step = "رمز الوصول وحساب واتساب"
            nums = (await call("GET", f"{waba_id}/phone_numbers", headers=auth, params={"fields": "id,display_phone_number,verified_name"})).get("data", [])
            n = next((x for x in nums if x["id"] == phone_id), None)
            if not n:
                raise RuntimeError("معرّف الرقم غير موجود في حساب واتساب هذا")
            done.append(step)
            if pin:
                step = "تفعيل الرقم"
                await call("POST", f"{phone_id}/register", headers=auth, json={"messaging_product": "whatsapp", "pin": pin})
                done.append(step)
            E.update(WA_TOKEN=token, WA_PHONE_ID=phone_id, WA_APP_SECRET=app_secret, WA_VERIFY_TOKEN=secrets.token_urlsafe(24))
            step = "سر التطبيق ورابط الاستقبال"  # Meta تتصل بالرابط أثناء هذه الخطوة
            await call("POST", f"{app_id}/subscriptions", data={"object": "whatsapp_business_account", "callback_url": callback, "verify_token": E["WA_VERIFY_TOKEN"],
                                                              "fields": "messages", "access_token": f"{app_id}|{app_secret}"})
            done.append(step)
            step = "استقبال رسائل الرقم"
            await call("POST", f"{waba_id}/subscribed_apps", headers=auth)
            done.append(step)
        except (RuntimeError, httpx.HTTPError, ValueError, KeyError) as e:
            E.update(old)
            msg = str(e)[:250] or type(e).__name__
            for x in (token, app_secret, pin):
                msg = msg.replace(x, "***") if x else msg
            raise StepError(done, step, msg)
    set_setting("wa_vault", Fernet(VAULT.encode()).encrypt(json.dumps(E).encode()).decode())
    set_setting("wa_number", f"{n.get('display_phone_number', '')}|{n.get('verified_name', '')}")
    return done


def disconnect():
    set_setting("wa_vault", "")
    set_setting("wa_number", "")
    E.update({k: os.environ.get(k, "").strip() for k in KEYS})


def ready():
    return all(E.values())


def signed(raw, header):
    want = "sha256=" + hmac.new(E["WA_APP_SECRET"].encode(), raw, hashlib.sha256).hexdigest()
    return bool(E["WA_APP_SECRET"]) and hmac.compare_digest(want.encode(), (header or "").encode())



async def post(body):
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{API}/{E['WA_PHONE_ID']}/messages", headers={"Authorization": f"Bearer {E['WA_TOKEN']}"},
                         json={"messaging_product": "whatsapp", **body})
    if r.status_code >= 400:
        try:
            e = r.json()["error"]
            msg = f"{e.get('code')}: {e.get('message')}"
        except (ValueError, KeyError):
            msg = f"HTTP {r.status_code}"
        raise RuntimeError(msg[:200])
    return r.json()


def target(c):
    return {"recipient_type": "individual", **({"to": c.phone} if c.phone else {"recipient": c.key[3:]})}


async def send(conv_id, msg_id, text, nxt=()):
    """يرسل الرد ويسجل حالة التسليم على رسالته."""
    with S() as s:
        c = s.get(Conv, conv_id)
        to, fake = target(c), c.key.startswith("wa:" + SIM)
    rows = [{"id": f"ask:{i}", "title": brain.live.items[i]["q"][:24], "description": brain.live.items[i]["q"][:72]} for i in nxt if i in brain.live.items][:10]
    if rows and len(text) <= 1024:
        body = {"type": "interactive", "interactive": {"type": "list", "body": {"text": text}, "action": {"button": "أسئلة ذات صلة", "sections": [{"title": "اختر سؤالًا", "rows": rows}]}}}
    else:
        body = {"type": "text", "text": {"preview_url": False, "body": text[:4096]}}
    ext, st = None, "sent"
    try:
        ext = "sim." + secrets.token_hex(8) if fake else (await post({**to, **body}))["messages"][0]["id"]
    except (RuntimeError, httpx.HTTPError, KeyError, IndexError) as e:
        log.warning("whatsapp send %s", e)
        st = f"failed {e}"[:60]
    with S() as s:
        m = s.get(Msg, msg_id)
        if m:
            m.ext, m.delivery = ext, st
            s.commit()
    return st == "sent"


def body_text(m):
    t = m.get("type")
    if t == "text":
        return m["text"]["body"]
    if t == "interactive":
        i = m["interactive"]
        r = i.get("list_reply") or i.get("button_reply") or {}
        x = brain.live.items.get(r.get("id", "").removeprefix("ask:"))
        return x["q"] if x else r.get("title", "")
    if t == "button":
        return m["button"].get("text", "")
    return None


def fresh(s, cid, ext, again):
    """صحيح إذا لم تُعالج الرسالة. عند الإعادة بعد توقف الخادم تُستأنف الرسالة المحفوظة التي بلا رد."""
    x = s.scalar(select(Msg.id).where(Msg.ext == ext))
    return not x or again and not s.scalar(select(Msg.id).where(Msg.conv_id == cid, Msg.id > x, Msg.role != "user").limit(1))


def put(s, cid, text, ext):
    if not s.scalar(select(Msg.id).where(Msg.ext == ext)):
        chat.add(s, cid, "user", text, ext=ext)


async def seen(id):
    try:
        await post({"status": "read", "message_id": id, "typing_indicator": {"type": "text"}})
    except (RuntimeError, httpx.HTTPError):
        pass


def later(co):
    t = asyncio.get_running_loop().create_task(co)
    bg.add(t)
    t.add_done_callback(bg.discard)


async def incoming(m, contacts, again=False):
    uid = m.get("from_user_id") or m.get("from")
    if not uid or not m.get("id"):
        return
    c = next((c for c in contacts if uid in (c.get("user_id"), c.get("wa_id"))), contacts[0] if len(contacts) == 1 else {})
    phone = re.sub(r"\D", "", m.get("from") or c.get("wa_id") or "")
    p = c.get("profile") or {}
    cid = chat.open_conv(f"wa:{uid}", "whatsapp", phone=phone, name=(p.get("name") or p.get("username") or "")[:100])
    text = body_text(m)
    if m.get("type") in ("reaction", "system", "unsupported"):
        return
    if text is None:
        with S() as s:
            if not fresh(s, cid, m["id"], again):
                return
            put(s, cid, {"audio": "[رسالة صوتية]", "image": "[صورة]", "document": "[ملف]", "location": "[موقع]"}.get(m.get("type"), "[مرفق]"), m["id"])
            conv = s.get(Conv, cid)
            conv.last_in, human = now(), conv.status == "human"
            t = "أقدر أقرأ الرسائل المكتوبة فقط. اكتب لي سؤالك، أو اكتب «موظف» وأحولك لفريقنا."
            r = None if human else chat.add(s, cid, "bot", t, kind="system")
            s.commit()
        if r:
            await send(cid, r.id, t)
        return
    text = text.strip()[:1000]
    if not text:
        return
    if not uid.startswith(SIM):
        later(seen(m["id"]))
        await asyncio.sleep(0)  # يبدأ إشعار القراءة قبل الرد
    managers = {re.sub(r"\D", "", x) for x in setting("wa_managers").split(",")} - {""}
    if phone and phone in managers and re.match(r"تحديث\s*[:：]", text):
        with S() as s:
            if not fresh(s, cid, m["id"], again):
                return
            put(s, cid, text, m["id"])
            s.commit()
        t = "وصل التحديث. وكيل التحديثات يجهز التعديل المقترح، واعتماده من لوحة التحكم."
        try:
            agents.start_draft(re.split("[:：]", text, maxsplit=1)[1], "رسالة واتساب من المدير", "المدير عبر واتساب")
        except ValueError as e:
            t = str(e)
        with S() as s:
            r = chat.add(s, cid, "bot", t, kind="system")
            s.commit()
        await send(cid, r.id, t)
        return
    if not chat.allow("wa:" + uid, 15):  # إغراق: تُحفظ الرسالة بلا رد
        with S() as s:
            put(s, cid, text, m["id"])
            s.commit()
        return
    r, mid = await chat.handle(cid, text, m["id"], again)
    if r:
        await send(cid, mid, r["text"], r["next"])


def status(x):
    with S() as s:
        m = s.scalar(select(Msg).where(Msg.ext == x.get("id")))
        rank = ["", "sent", "delivered", "read"]
        new = x.get("status", "")
        if m and (new == "failed" or new in rank and m.delivery in rank and rank.index(new) > rank.index(m.delivery)):
            e = (x.get("errors") or [{}])[0]
            m.delivery = f"failed {e.get('code', '')} {e.get('title', '')}"[:60].strip() if new == "failed" else new
            s.commit()


async def process(raw, again=False):
    try:
        for entry in json.loads(raw).get("entry", []):
            for ch in entry.get("changes", []):
                v = ch.get("value", {})
                if ch.get("field") != "messages" or v.get("metadata", {}).get("phone_number_id") != E["WA_PHONE_ID"]:
                    continue
                for x in v.get("statuses", []):
                    await safe(status, x)
                for m in v.get("messages", []):
                    await safe(incoming, m, v.get("contacts", []), again)
    except (ValueError, AttributeError, TypeError):
        log.warning("whatsapp webhook: unreadable body")


async def safe(f, *a):
    """رسالة واحدة معطوبة لا توقف بقية الدفعة."""
    try:
        r = f(*a)
        if asyncio.iscoroutine(r):
            await r
    except Exception:
        log.exception("whatsapp %s", f.__name__)


def accept(raw):
    """يحفظ الرسالة قبل أن نؤكد استلامها لـMeta، لأنها لا تعيد إرسال ما أكدناه."""
    with S() as s:
        x = Hook(raw=raw)
        s.add(x)
        s.commit()
        run(x.id, raw)


def replay():
    with S() as s:
        s.execute(delete(Hook).where(Hook.at < now() - timedelta(hours=24)))
        s.commit()
        for x in s.scalars(select(Hook).order_by(Hook.id)).all():
            run(x.id, x.raw, True)


def run(id, raw, again=False):
    async def go():
        await process(raw, again)
        with S() as s:
            s.execute(delete(Hook).where(Hook.id == id))
            s.commit()
    later(go())


def window_open(c):
    return c.channel != "whatsapp" or bool(c.last_in and now() - c.last_in < timedelta(hours=24))


def month_count():
    t = now().astimezone(RIYADH).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    with S() as s:
        return s.scalar(select(func.count()).select_from(Msg).join(Conv, Conv.id == Msg.conv_id)
                        .where(Conv.channel == "whatsapp", Msg.role.in_(["bot", "human"]), Msg.ext.is_not(None), Msg.ext.not_like("sim.%"), Msg.at >= t))
