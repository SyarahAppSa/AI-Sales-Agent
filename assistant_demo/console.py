"""واجهة لوحة التحكم: الدخول والصلاحيات وكل عمليات المدير والفريق."""
import hashlib
import hmac
import os
import re
import secrets
import time
from collections import defaultdict, deque
from datetime import date, timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select

import agents
import brain
import chat
import voice
import whatsapp
from db import (DEFAULTS, REAL, RIYADH, Ack, Audit, Brief, Case, Conv, Gap, Item, Lead, Login, Msg, Proposal, Revision, Run, S, Source, User, audit,
                now, set_setting, setting)

api = APIRouter(prefix="/console/api")
SETUP = os.environ.get("SETUP_TOKEN", "").strip()
# المرحلة التجريبية: رابط خاص يدخل كمدير بلا حساب. حذف المتغير يقفله ويُخرج من دخل به.
TRIAL_KEY = os.environ.get("TRIAL_KEY", "").strip()
TRIAL_USER = "trial@local"
sha = lambda t: hashlib.sha256(t.encode()).hexdigest()  # noqa: E731


def hash_pw(p, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + ":" + hashlib.scrypt(p.encode(), salt=salt, n=2 ** 14, r=8, p=1).hex()


def check_pw(p, h):
    return hmac.compare_digest(hash_pw(p, bytes.fromhex(h.split(":")[0])), h)


DUMMY = hash_pw(secrets.token_hex(8))
tries: dict[str, deque] = defaultdict(deque)


def fail(msg, code=400):
    raise HTTPException(code, msg)


def throttle(*keys):
    t = time.time()
    if len(tries) > 5000:
        tries.clear()
    for k in keys:
        d = tries[k]
        while d and t - d[0] > 900:
            d.popleft()
        if len(d) >= 10:
            fail("محاولات كثيرة. انتظر ربع ساعة ثم حاول مرة ثانية.", 429)
        d.append(t)


def ip(req):
    """Render خلف Cloudflare، وآخر قيمة في X-Forwarded-For عنوانها هي لا عنوان الزائر."""
    h = req.headers
    return (h.get("cf-connecting-ip") or h.get("true-client-ip") or h.get("x-forwarded-for", "").split(",")[-1].strip() or (req.client.host if req.client else "?"))[:64]


def guard(req: Request):
    if req.method != "GET" and req.headers.get("x-console") != "1":
        fail("طلب غير مقبول", 403)


def user(req: Request, _=Depends(guard)):
    t = req.cookies.get("sid")
    with S() as s:
        x = s.get(Login, sha(t)) if t else None
        u = s.get(User, x.user_id) if x and x.until > now() else None
        if not u or not u.active or (u.email == TRIAL_USER and not TRIAL_KEY):
            fail("سجل الدخول أولًا", 401)
        return u


def manager(u: User = Depends(user)):
    if u.role != "manager":
        fail("هذه الصفحة للمدير فقط", 403)
    return u


def login_as(resp, req, uid):
    t = secrets.token_urlsafe(32)
    with S() as s:
        s.add(Login(token=sha(t), user_id=uid, until=now() + timedelta(days=14)))
        s.commit()
    resp.set_cookie("sid", t, max_age=14 * 86400, httponly=True, samesite="strict", path="/console",
                    secure=req.headers.get("x-forwarded-proto", req.url.scheme) == "https")


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


@api.post("/login", dependencies=[Depends(guard)])
def login(b: LoginIn, req: Request, resp: Response):
    mail = b.email.strip().lower()
    throttle("ip:" + ip(req), "u:" + mail)
    with S() as s:
        u = s.scalar(select(User).where(User.email == mail))
    ok = check_pw(b.password, u.pw if u and u.pw else DUMMY)
    if not (ok and u and u.pw and u.active):
        fail("البريد أو كلمة المرور غير صحيحة", 401)
    tries.pop("u:" + mail, None)
    login_as(resp, req, u.id)
    return {"ok": True}


class Trial(BaseModel):
    key: str = Field(max_length=100)


@api.post("/trial", dependencies=[Depends(guard)])
def trial(b: Trial, req: Request, resp: Response):
    if not TRIAL_KEY or not hmac.compare_digest(sha(b.key), sha(TRIAL_KEY)):
        throttle("trial:" + ip(req))
        fail("رابط الدخول التجريبي غير صحيح أو أُوقف", 404)
    with S() as s:
        u = s.scalar(select(User).where(User.email == TRIAL_USER))
        if not u:
            u = User(email=TRIAL_USER, name="مدير المنشأة", role="manager")
            s.add(u)
        audit(s, u.name, "دخل بالرابط التجريبي")
        s.commit()
        login_as(resp, req, u.id)
    return {"ok": True}


class Accept(BaseModel):
    token: str = Field(max_length=100)
    email: str = Field("", max_length=200)
    name: str = Field("", max_length=80)
    password: str = Field(min_length=10, max_length=200)


@api.get("/invite/{token}")
def invite_info(token: str, req: Request):
    throttle("inv:" + ip(req))
    with S() as s:
        if SETUP and hmac.compare_digest(sha(token), sha(SETUP)) and not s.scalar(select(User.id).where(User.email != TRIAL_USER).limit(1)):
            return {"first": True}
        u = s.scalar(select(User).where(User.invite == sha(token), User.invite_until > now(), User.active))
        return {"first": False, "email": u.email, "name": u.name} if u else fail("الرابط منتهي أو مستخدم من قبل. اطلب رابطًا جديدًا من المدير.", 404)


@api.post("/accept", dependencies=[Depends(guard)])
def accept(b: Accept, req: Request, resp: Response):
    info = invite_info(b.token, req)
    with S() as s:
        if info["first"]:
            mail = b.email.strip().lower()
            if not re.fullmatch(r"\S+@\S+\.\S+", mail) or not b.name.strip():
                fail("اكتب اسمك وبريدك الصحيح")
            u = User(email=mail, name=b.name.strip(), role="manager")
            s.add(u)
        else:
            u = s.scalar(select(User).where(User.invite == sha(b.token)))
        u.pw, u.invite, u.invite_until = hash_pw(b.password), None, None
        s.flush()
        for x in s.scalars(select(Login).where(Login.user_id == u.id)):
            s.delete(x)
        audit(s, u.name, "فعّل حسابه")
        s.commit()
        login_as(resp, req, u.id)
    return {"ok": True}


@api.post("/logout")
def logout(req: Request, resp: Response, u=Depends(user)):
    with S() as s:
        x = s.get(Login, sha(req.cookies["sid"]))
        if x:
            s.delete(x)
            s.commit()
    resp.delete_cookie("sid", path="/console")
    return {"ok": True}


def silent():
    """محادثات مع موظف آخر رسالة فيها من العميل."""
    last = select(func.max(Msg.id)).where(Msg.conv_id == Conv.id, Msg.role != "system").correlate(Conv).scalar_subquery()
    return and_(Conv.status == "human", select(Msg.role).where(Msg.id == last).scalar_subquery() == "user")


def badges(s, u):
    acked = select(Ack.brief_id).where(Ack.user_id == u.id)
    return {"inbox": s.scalar(select(func.count()).select_from(Conv).where(or_(Conv.status == "waiting", silent()))),
            "updates": s.scalar(select(func.count()).where(Proposal.status == "pending")),
            "gaps": s.scalar(select(func.count()).where(Gap.status == "open")),
            "team": s.scalar(select(func.count()).where(Brief.id.not_in(acked), Brief.at >= u.created)),
            "leads": s.scalar(select(func.count()).select_from(Lead).join(Conv, Conv.id == Lead.conv_id).where(Lead.stage == "new", Lead.heat != "cold", REAL)),
            "tests": s.scalar(select(func.count()).where(Case.ok.is_(False))),
            "quality": s.scalar(select(func.count()).where(or_(Msg.score == 0, Msg.rating == 0)))}


@api.get("/me")
def me(u=Depends(user)):
    with S() as s:
        return {"id": u.id, "name": u.name, "role": u.role, "email": u.email, "badges": badges(s, u), "bot_on": setting("bot_on") == "1",
                "ai": bool(brain.client), "tts": bool(voice.KEY), "wa": whatsapp.ready()}


@api.get("/home")
def home(u=Depends(user)):
    t = now().astimezone(RIYADH).replace(hour=0, minute=0, second=0, microsecond=0)
    with S() as s:
        rep = s.scalar(select(Run).where(Run.agent == "report", Run.status == "done").order_by(Run.id.desc()).limit(1))
        last = {}
        for r in s.scalars(select(Run).where(Run.id.in_(select(func.max(Run.id)).group_by(Run.agent)))):
            last[r.agent] = r.dict("status", "summary", "at", "ended", "by")
        wait = [conv_row(s, c) for c in s.scalars(select(Conv).where(Conv.status == "waiting").order_by(Conv.last_in).limit(5))]
        bad = s.scalars(select(Source).where(Source.active, Source.error.is_not(None))).all()
        if u.role != "manager":
            return {"today": {k: v for k, v in agents.stats(t).items() if "usd" not in k}, "badges": badges(s, u), "waiting": wait, "report": None, "errors": [], "agents": []}
        return {"today": agents.stats(t), "badges": badges(s, u), "report": rep and rep.dict("summary", "ended"), "waiting": wait, "errors": [f"{x.name}: {x.error}" for x in bad],
                "agents": [{"id": k, "name": n, "about": a, "last": last.get(k)} for k, (n, a) in agents.AGENTS.items()], "wa_month": whatsapp.month_count()}


# ---------- المحادثات ----------
def conv_row(s, c):
    m = s.scalar(select(Msg).where(Msg.conv_id == c.id).order_by(Msg.id.desc()).limit(1))
    return c.dict("id", "channel", "name", "phone", "status", "reason", "owner", "updated", "last_in") | {"last": m.text[:120] if m else "", "last_role": m.role if m else ""}


@api.get("/convs")
def convs(status: str = "", channel: str = "", q: str = "", u=Depends(user)):
    w = select(Conv).order_by(Conv.updated.desc()).limit(100)
    if status == "mine":
        w = w.where(Conv.status == "human", Conv.owner == u.name)
    elif status == "waiting":
        w = w.where(or_(Conv.status == "waiting", silent()))
    elif status:
        w = w.where(Conv.status == status)
    if channel:
        w = w.where(Conv.channel == channel)
    if q.strip():
        k = q.strip()[:80]
        w = w.where(or_(Conv.name.contains(k, autoescape=True), Conv.phone.contains(k.lstrip("0+"), autoescape=True),
                        Conv.id.in_(select(Msg.conv_id).where(Msg.text.contains(k, autoescape=True)))))
    with S() as s:
        return [conv_row(s, c) for c in s.scalars(w)]


def get(s, model, id):
    return s.get(model, id) or fail("غير موجود", 404)


@api.get("/convs/{id}")
def conv(id: int, u=Depends(user)):
    with S() as s:
        c = get(s, Conv, id)
        ms = s.scalars(select(Msg).where(Msg.conv_id == id).order_by(Msg.id.desc()).limit(300)).all()[::-1]
        titles = {i: x["q"] for i, x in brain.live.items.items()}
        return c.dict() | {"key": "", "window": whatsapp.window_open(c),
                           "msgs": [m.dict("id", "role", "text", "kind", "item_id", "engine", "author", "rating", "score", "score_note", "delivery", "at", "ms") | {"title": titles.get(m.item_id)} for m in ms]}


class Text(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@api.post("/convs/{id}/reply")
async def reply(id: int, b: Text, u=Depends(user)):
    with S() as s:
        c = get(s, Conv, id)
        if not whatsapp.window_open(c):
            fail("مرت 24 ساعة على آخر رسالة من العميل، وواتساب لا يسمح بالرد إلا بعد أن يراسلكم من جديد.")
        if c.status == "human" and c.owner != u.name:
            fail(f"المحادثة مع {c.owner}. اضغط «استلم» إذا أردت توليها.")
        c.status, c.owner, c.handoff = "human", u.name, True
        m = chat.add(s, id, "human", b.text.strip(), author=u.name)
        s.commit()
        mid, wa = m.id, c.channel == "whatsapp"
    if wa and not await whatsapp.send(id, mid, b.text.strip()):
        fail("لم تصل الرسالة لواتساب. تفاصيل الخطأ تحت الرسالة.", 502)
    return {"ok": True}


@api.post("/convs/{id}/assist")
async def assist(id: int, u=Depends(user)):
    with S() as s:
        get(s, Conv, id)
        h = [(m.role, m.text[:1500]) for m in s.scalars(select(Msg).where(Msg.conv_id == id, Msg.role != "system").order_by(Msg.id.desc()).limit(20))][::-1]
    if not brain.client or not brain.budget():
        fail("الاقتراح غير متاح الآن. اكتب ردك بنفسك.", 503)
    try:
        return await brain.assist(h)
    except (brain.anthropic.APIError, ValueError, KeyError, StopIteration):
        fail("تعذر تجهيز الاقتراح. حاول مرة ثانية أو اكتب ردك بنفسك.", 502)


def same_person(s, c):
    """المحادثات بنفس آخر 9 خانات من الجوال. رقم واتساب مؤكد من Meta، ورقم الموقع كتبه الزائر بنفسه ويحتاج تأكيد المدير."""
    p = re.sub(r"\D", "", c.phone)[-9:]
    cs = s.scalars(select(Conv).where(or_(Conv.id == c.id, *([Conv.phone.endswith(p)] if len(p) == 9 else []))).order_by(Conv.id)).all()
    return [(x, x.id == c.id or x.channel == c.channel == "whatsapp") for x in cs]


def pick(s, c, ids):
    want = {int(i) for i in ids.split(",") if i.isdigit()}
    return [x for x, sure in same_person(s, c) if (x.id in want if want else sure)]


@api.get("/convs/{id}/person")
def person(id: int, u=Depends(manager)):
    with S() as s:
        return [conv_row(s, x) | {"email": x.email, "sure": sure} for x, sure in same_person(s, get(s, Conv, id))]


@api.get("/convs/{id}/export")
def export(id: int, ids: str = "", u=Depends(manager)):
    with S() as s:
        c = get(s, Conv, id)
        cs = pick(s, c, ids)
        out = [x.dict("channel", "name", "phone", "email", "created", "reason") | {"messages": [m.dict("role", "text", "at") for m in s.scalars(select(Msg).where(Msg.conv_id == x.id).order_by(Msg.id))]} for x in cs]
        audit(s, u.name, f"صدّر بيانات عميل ({len(cs)} محادثة)")
        s.commit()
    return {"conversations": out}


@api.post("/convs/{id}/{act}")
def conv_act(id: int, act: str, u=Depends(user)):
    with S() as s:
        c = get(s, Conv, id)
        if act == "take":
            c.status, c.owner, c.handoff = "human", u.name, True
            t = f"استلم {u.name} المحادثة"
        elif act == "release":
            c.status, c.owner = "bot", ""
            t = f"أعاد {u.name} المحادثة للمساعد الآلي"
        elif act == "close":
            c.status, c.owner = "closed", ""
            t = f"أنهى {u.name} المحادثة"
        else:
            fail("إجراء غير معروف", 404)
        chat.add(s, id, "system", t)
        s.commit()
    return {"ok": True}


@api.delete("/convs/{id}")
def conv_del(id: int, ids: str = "", u=Depends(manager)):
    with S() as s:
        c = get(s, Conv, id)
        cs = pick(s, c, ids) if ids else [c]
        s.execute(delete(Gap).where(Gap.conv_id.in_([x.id for x in cs])))
        for x in cs:
            s.delete(x)
        audit(s, u.name, f"حذف بيانات عميل ({len(cs)} محادثة)" if ids else f"حذف المحادثة رقم {id}")
        s.commit()
    return {"ok": True}


# ---------- التحديثات ----------
@api.get("/proposals")
def proposals(status: str = "pending", u=Depends(manager)):
    w = select(Proposal).order_by(Proposal.id.desc()).limit(100)
    w = w.where(Proposal.status == "pending") if status == "pending" else w.where(Proposal.status != "pending")
    with S() as s:
        out = []
        for p in s.scalars(w):
            b, a = p.before or {}, p.after or {}
            d = p.dict() | {"diff": agents.diff(b.get("a"), a.get("a")), "stale": p.status == "pending" and agents.stale(p, s.get(Item, p.item_id))}
            d["source"] = re.sub(r"\s*\(gap:\d+\)", "", d["source"])
            out.append(d)
        return out


class After(BaseModel):
    cat: str = Field(max_length=20)
    q: str = Field(min_length=3, max_length=200)
    a: str = Field(min_length=3, max_length=2000)
    s: str = Field("", max_length=2500)
    alt: list[str] = Field(default=[], max_length=15)
    next: list[str] = Field(default=[], max_length=3)
    expires: date | None = None
    brief: str = Field("", max_length=2000)

    def clean(self):
        if self.cat not in agents.CATS:
            fail("اختر قسمًا صحيحًا")
        d = self.model_dump(exclude={"brief"}, mode="json")
        d["q"], d["a"] = d["q"].strip(), d["a"].strip()
        d["s"] = d["s"].strip() or d["a"]
        d["alt"] = [x.strip()[:200] for x in d["alt"] if x.strip()]
        d["next"] = [x for x in d["next"] if x in brain.live.items]
        return d


@api.put("/proposals/{id}")
def prop_edit(id: int, b: After, u=Depends(manager)):
    with S() as s:
        p = get(s, Proposal, id)
        if p.status != "pending" or not p.after:
            fail("لا يمكن تعديل هذا الاقتراح")
        p.after, p.brief, p.results = b.clean(), b.brief.strip(), None
        s.commit()
    return {"ok": True}


@api.post("/proposals/{id}/publish")
async def prop_publish(id: int, force: bool = False, u=Depends(manager)):
    try:
        return await agents.publish(id, u.name, force)
    except ValueError as e:
        fail(str(e))


@api.post("/proposals/{id}/reject")
def prop_reject(id: int, u=Depends(manager)):
    with S() as s:
        p = get(s, Proposal, id)
        if p.status != "pending":
            fail("هذا الاقتراح غير معلق")
        p.status, p.decided = "rejected", now()
        audit(s, u.name, f"رفض اقتراحًا على «{(p.after or p.before or {}).get('q', p.item_id)}»")
        s.commit()
    return {"ok": True}


class Update(BaseModel):
    text: str = Field(min_length=10, max_length=60000)


def run(f, *a):
    try:
        return {"run": f(*a) or fail("هذا الوكيل يعمل الآن، انتظر حتى ينتهي.")}
    except ValueError as e:
        fail(str(e))


@api.post("/updates")
async def new_update(b: Update, u=Depends(manager)):
    return run(agents.start_draft, b.text, f"تحديث كتبه {u.name}", u.name)


@api.get("/sources")
def sources(u=Depends(manager)):
    with S() as s:
        return [x.dict("id", "name", "url", "active", "checked", "changed", "error") for x in s.scalars(select(Source).order_by(Source.id))]


class SourceIn(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    url: str = Field(min_length=10, max_length=500)


@api.post("/sources")
async def source_add(b: SourceIn, u=Depends(manager)):
    try:
        t = await agents.fetch(b.url.strip())
    except (httpx.HTTPError, ValueError, OSError) as e:
        fail(f"تعذرت قراءة الرابط: {str(e)[:150] or type(e).__name__}")
    with S() as s:
        if s.scalar(select(Source.id).where(Source.url == b.url.strip())):
            fail("هذا الرابط مضاف من قبل")
        s.add(Source(name=b.name.strip(), url=b.url.strip()))
        audit(s, u.name, f"أضاف مصدرًا: {b.name}")
        s.commit()
    return {"ok": True, "chars": len(t)}


@api.delete("/sources/{id}")
def source_del(id: int, u=Depends(manager)):
    with S() as s:
        x = get(s, Source, id)
        audit(s, u.name, f"حذف مصدرًا: {x.name}")
        s.delete(x)
        s.commit()
    return {"ok": True}


# ---------- الفجوات ----------
@api.get("/gaps")
def gap_list(u=Depends(manager)):
    with S() as s:
        return [g.dict() for g in s.scalars(select(Gap).where(Gap.status == "open").order_by(Gap.n.desc(), Gap.id.desc()).limit(200))]


@api.post("/gaps/{id}/answer")
async def gap_answer(id: int, b: Text, u=Depends(manager)):
    with S() as s:
        g = get(s, Gap, id)
    return run(agents.start_draft, b.text, f"جواب {u.name} على سؤال عملاء (gap:{id})", u.name, "answer", g.q)


@api.post("/gaps/{id}/ignore")
def gap_ignore(id: int, u=Depends(manager)):
    with S() as s:
        get(s, Gap, id).status = "ignored"
        s.commit()
    return {"ok": True}


# ---------- البنك ----------
@api.get("/items")
def items(u=Depends(user)):
    with S() as s:
        used = dict(s.execute(select(Msg.item_id, func.count()).where(Msg.role == "bot", Msg.at > now() - timedelta(days=30)).group_by(Msg.item_id)).all())
        return {"cats": CATS, "items": [x.dict() | {"used": used.get(x.id, 0)} for x in s.scalars(select(Item).order_by(Item.pos, Item.id))]}


CATS: list = []


class ItemIn(After):
    id: str = Field("", max_length=60)


@api.post("/items")
def item_save(b: ItemIn, u=Depends(manager)):
    """تعديل يدوي: ينشئ اقتراحًا، ثم تنشره الواجهة بنفس طريق الاختبار."""
    d = b.clean()
    with S() as s:
        x = s.get(Item, b.id) if b.id else None
        if b.id and not x:
            fail("غير موجود", 404)
        iid = b.id or "m_" + secrets.token_hex(4)
        for old in s.scalars(select(Proposal).where(Proposal.status == "pending", Proposal.item_id == iid)):
            old.status, old.decided = "replaced", now()
        p = Proposal(kind="edit" if x and x.active else "add", item_id=iid, before=agents.snap(x) if x and x.active else None, after=d, by=u.name, source=f"تعديل {u.name}",
                     reason="تعديل يدوي" if x else "إضافة يدوية", brief=b.brief.strip(), tests=[d["q"], *d["alt"][:2]])
        s.add(p)
        s.commit()
        return {"proposal": p.id}


@api.post("/items/{id}/stop")
async def item_stop(id: str, u=Depends(manager)):
    with S() as s:
        x = get(s, Item, id)
        p = Proposal(kind="remove", item_id=id, before=agents.snap(x), after=None, by=u.name, source=u.name, reason="إيقاف يدوي", brief="أوقفنا هذه الإجابة، ولن يذكرها المساعد للعملاء.")
        s.add(p)
        s.commit()
        pid = p.id
    return await agents.publish(pid, u.name, True)


@api.get("/items/{id}/history")
def history(id: str, u=Depends(manager)):
    with S() as s:
        return [r.dict() for r in s.scalars(select(Revision).where(Revision.item_id == id).order_by(Revision.id.desc()).limit(30))]


@api.post("/revisions/{id}/undo")
async def undo(id: int, u=Depends(manager)):
    """يرجع الإجابة لما كانت عليه قبل هذا التعديل."""
    with S() as s:
        r = get(s, Revision, id)
        x = get(s, Item, r.item_id)
        p = Proposal(kind="edit" if r.before else "remove", item_id=r.item_id, before=agents.snap(x) if x.active else None, after=r.before, by=u.name, source=f"تراجع {u.name}",
                     reason="تراجع عن تعديل سابق", brief="رجعنا للإجابة السابقة: " + (r.before or {}).get("a", "أوقفنا هذه الإجابة."))
        s.add(p)
        s.commit()
        pid = p.id
    return await agents.publish(pid, u.name, True)


@api.post("/try")
async def playground(b: Text, u=Depends(user)):
    r = await brain.answer(b.text[:400])
    x = brain.live.items.get(r["id"])
    return {k: r[k] for k in ("text", "kind", "engine", "ms", "id")} | {"title": x and x["q"]}


# ---------- الفريق ----------
@api.get("/briefs")
def briefs(u=Depends(user)):
    with S() as s:
        us = {x.id: x.name for x in s.scalars(select(User).where(User.active))}
        out = []
        for b in s.scalars(select(Brief).order_by(Brief.id.desc()).limit(60)):
            ids = s.scalars(select(Ack.user_id).where(Ack.brief_id == b.id)).all()
            x = brain.live.items.get(b.item_id)
            out.append(b.dict() | {"mine": u.id in ids, "answer": x and x["a"], "read": [us[i] for i in ids if i in us], "unread": [n for i, n in us.items() if i not in ids] if u.role == "manager" else []})
        return out


@api.post("/briefs/{id}/ack")
def ack(id: int, u=Depends(user)):
    with S() as s:
        get(s, Brief, id)
        s.merge(Ack(brief_id=id, user_id=u.id))
        s.commit()
    return {"ok": True}


# ---------- الجودة والاختبارات ----------
@api.get("/quality")
def quality(u=Depends(manager)):
    with S() as s:
        rows = s.scalars(select(Msg).where(or_(Msg.score == 0, Msg.rating == 0)).order_by(Msg.id.desc()).limit(80)).all()
        out = []
        for m in rows:
            q = s.scalar(select(Msg.text).where(Msg.conv_id == m.conv_id, Msg.id < m.id, Msg.role == "user").order_by(Msg.id.desc()).limit(1))
            out.append(m.dict("id", "conv_id", "text", "item_id", "score", "score_note", "rating", "at") | {"q": q})
        return out


@api.post("/quality/{id}/ok")
def quality_ok(id: int, u=Depends(manager)):
    with S() as s:
        m = get(s, Msg, id)
        m.score, m.rating = 1, None if m.rating == 0 else m.rating
        s.commit()
    return {"ok": True}


@api.get("/sim")
def sim(u=Depends(manager)):
    with S() as s:
        r = s.scalar(select(Run).where(Run.agent == "sim", Run.status == "done").order_by(Run.id.desc()).limit(1))
        return r and {"at": r.ended.isoformat(), "summary": r.summary, "rows": r.data["rows"]}


class Q(BaseModel):
    q: str = Field(min_length=3, max_length=300)


@api.post("/gaps")
def gap_add(b: Q, u=Depends(manager)):
    with S() as s:
        chat.gap(s, b.q.strip())
        s.commit()
    return {"ok": True}


@api.get("/cases")
def cases(u=Depends(manager)):
    with S() as s:
        return [c.dict() for c in s.scalars(select(Case).order_by(Case.ok, Case.id))]


class CaseIn(BaseModel):
    q: str = Field(min_length=3, max_length=300)
    expect: str = Field("", max_length=60)
    must: str = Field("", max_length=100)


@api.post("/cases")
def case_add(b: CaseIn, u=Depends(manager)):
    if not b.expect and not b.must:
        fail("اختر الإجابة المتوقعة أو اكتب نصًا يجب أن يظهر")
    with S() as s:
        s.add(Case(**b.model_dump()))
        s.commit()
    return {"ok": True}


@api.delete("/cases/{id}")
def case_del(id: int, u=Depends(manager)):
    with S() as s:
        s.delete(get(s, Case, id))
        s.commit()
    return {"ok": True}


# ---------- الوكلاء والتحليلات ----------
@api.post("/run/{name}")
async def run_agent(name: str, u=Depends(manager)):
    if name not in agents.FUNCS:
        fail("غير موجود", 404)
    return run(agents.start, name, u.name)


@api.get("/runs")
def runs(agent: str = "", u=Depends(manager)):
    w = select(Run).order_by(Run.id.desc()).limit(60)
    with S() as s:
        return [r.dict("id", "agent", "status", "summary", "cost", "by", "at", "ended") for r in s.scalars(w.where(Run.agent == agent) if agent else w)]


@api.get("/runs/{id}")
def run_one(id: int, u=Depends(manager)):
    with S() as s:
        return get(s, Run, id).dict("id", "agent", "status", "summary", "cost")


@api.get("/analytics")
def analytics(days: int = 7, u=Depends(manager)):
    days = min(max(days, 1), 90)
    t = now().astimezone(RIYADH).replace(hour=0, minute=0, second=0, microsecond=0)
    since = t - timedelta(days=days - 1)
    with S() as s:
        by = defaultdict(lambda: [0, 0])
        for at, h in s.execute(select(Conv.created, Conv.handoff).where(Conv.created >= since, REAL)):
            by[at.astimezone(RIYADH).date()][int(h)] += 1
    line = [[(since + timedelta(days=i)).date().isoformat(), *by[(since + timedelta(days=i)).date()]] for i in range(days)]
    return agents.stats(since) | {"line": line, "prev": agents.stats(since - timedelta(days=days), since)}


# ---------- الإعدادات ----------
@api.get("/settings")
def settings(req: Request, u=Depends(manager)):
    host = req.headers.get("x-forwarded-host") or req.headers.get("host")
    with S() as s:
        return {"values": {k: setting(k) for k in DEFAULTS}, "spent": round(agents.spent_today(), 2),
                "wa": {k: bool(v) for k, v in whatsapp.E.items()} | {"url": f"https://{host}/webhooks/whatsapp", "month": whatsapp.month_count(), "ready": whatsapp.ready(), "number": setting("wa_number").split("|"), "saved": bool(setting("wa_vault"))},
                "vault": bool(whatsapp.VAULT), "trial_number": os.environ.get("WA_TRIAL_NUMBER", ""), "models": {"reply": brain.MODEL, "agents": agents.MODELS[0]},
                "users": [x.dict("id", "name", "email", "role", "active") | {"joined": bool(x.pw)} for x in s.scalars(select(User).order_by(User.id))],
                "audit": [a.dict("who", "what", "at") for a in s.scalars(select(Audit).order_by(Audit.id.desc()).limit(60))]}


class WaIn(BaseModel):
    token: str = Field(min_length=20, max_length=1000, pattern=r"^\S+$")
    phone_id: str = Field(pattern=r"^\d{5,25}$")
    waba_id: str = Field(pattern=r"^\d{5,25}$")
    app_id: str = Field(pattern=r"^\d{5,25}$")
    app_secret: str = Field(pattern=r"^[0-9a-fA-F]{32}$")
    pin: str = Field("", pattern=r"^(\d{6})?$")


@api.post("/whatsapp")
async def wa_connect(b: WaIn, req: Request, u=Depends(manager)):
    host = req.headers.get("x-forwarded-host") or req.headers.get("host")
    try:
        done = await whatsapp.connect(**b.model_dump(), callback=f"https://{host}/webhooks/whatsapp")
    except whatsapp.StepError as e:
        return {"ok": False, "done": e.done, "step": e.step, "error": e.msg}
    with S() as s:
        audit(s, u.name, "ربط رقم واتساب")
        s.commit()
    return {"ok": True, "done": done}


@api.delete("/whatsapp")
def wa_off(u=Depends(manager)):
    whatsapp.disconnect()
    with S() as s:
        audit(s, u.name, "فصل رقم واتساب")
        s.commit()
    return {"ok": True}


class SimIn(BaseModel):
    phone: str = Field(pattern=r"^(\+?966|0)?5\d{8}$")
    text: str = Field("", max_length=1000)
    item: str = Field("", max_length=60)


def sim_thread(s, phone):
    c = s.scalar(select(Conv).where(Conv.key == f"wa:{whatsapp.SIM}{phone}"))
    if not c:
        return {"status": "bot", "msgs": [], "rows": []}
    ms = s.scalars(select(Msg).where(Msg.conv_id == c.id, Msg.role != "system").order_by(Msg.id.desc()).limit(60)).all()[::-1]
    x = brain.live.items.get(ms[-1].item_id) if ms and ms[-1].role == "bot" and ms[-1].kind == "bank" else None
    return {"id": c.id, "status": c.status, "msgs": [m.dict("id", "role", "text", "at", "ms", "author") for m in ms],
            "rows": [{"id": i, "title": brain.live.items[i]["q"]} for i in x["next"] if i in brain.live.items] if x else []}


@api.get("/wa/sim")
def sim_get(phone: str, u=Depends(manager)):
    with S() as s:
        return sim_thread(s, "966" + re.sub(r"\D", "", phone)[-9:])


@api.post("/wa/sim")
async def sim_send(b: SimIn, u=Depends(manager)):
    """رسالة عميل افتراضي تمر بنفس معالجة رسائل Meta."""
    p = "966" + re.sub(r"\D", "", b.phone)[-9:]
    m = {"from": p, "from_user_id": whatsapp.SIM + p, "id": "simin." + secrets.token_hex(8), "type": "text", "text": {"body": b.text}}
    if b.item:
        m |= {"type": "interactive", "interactive": {"type": "list_reply", "list_reply": {"id": "ask:" + b.item, "title": b.text}}}
    await whatsapp.incoming(m, [{"user_id": whatsapp.SIM + p, "profile": {"name": "عميل المحاكاة"}}])
    with S() as s:
        return sim_thread(s, p)


# ---------- فرص البيع
@api.get("/leads")
def leads(u=Depends(user)):
    with S() as s:
        return [l.dict() | c.dict("channel", "name", "phone", "email", "last_in") | {"id": l.id, "sim": c.key.startswith("wa:" + whatsapp.SIM)} for l, c in
                s.execute(select(Lead, Conv).join(Conv, Conv.id == Lead.conv_id).order_by(Lead.value.desc().nulls_last(), Lead.id.desc()).limit(500)).all()]


class LeadIn(BaseModel):
    stage: str = Field(pattern="^(new|contacted|won|lost)$")
    note: str = Field("", max_length=500)


@api.put("/leads/{id}")
def lead_save(id: int, b: LeadIn, u=Depends(user)):
    with S() as s:
        l = get(s, Lead, id)
        l.stage, l.note, l.owner = b.stage, b.note.strip(), u.name
        s.commit()
    return {"ok": True}


class SettingsIn(BaseModel):
    bot_on: str | None = Field(None, pattern="^[01]$")
    retention_days: int | None = Field(None, ge=1, le=730)
    agent_daily_usd: float | None = Field(None, ge=0, le=500)
    wa_managers: str | None = Field(None, max_length=300)
    say: str | None = Field(None, max_length=4000)
    widget_sites: str | None = Field(None, max_length=600, pattern=r"^(https://[a-z0-9.-]+(\s+|$))*$")


@api.post("/settings")
def settings_save(b: SettingsIn, u=Depends(manager)):
    names = {"bot_on": "تشغيل المساعد", "retention_days": "مدة حفظ المحادثات", "agent_daily_usd": "حد صرف الوكلاء", "wa_managers": "أرقام المدراء في واتساب", "say": "قاموس النطق", "widget_sites": "مواقع الويدجت"}
    d = b.model_dump(exclude_none=True)
    for k, v in d.items():
        set_setting(k, v)
    with S() as s:
        audit(s, u.name, "غيّر: " + "، ".join(names[k] + (f" إلى {d[k]}" if k not in ("say", "wa_managers", "bot_on", "widget_sites") else " (إيقاف)" if d[k] == "0" else "") for k in d))
        s.commit()
    return {"ok": True}


class Invite(BaseModel):
    email: str = Field(pattern=r"^\S+@\S+\.\S+$", max_length=200)
    name: str = Field(min_length=2, max_length=80)
    role: str = Field(pattern="^(manager|agent)$")


@api.post("/users")
def invite(b: Invite, req: Request, u=Depends(manager)):
    """ينشئ العضو أو يجدد رابطه (وهو أيضًا طريق استعادة كلمة المرور)."""
    t, mail = secrets.token_urlsafe(24), b.email.strip().lower()
    with S() as s:
        x = s.scalar(select(User).where(User.email == mail))
        if not x:
            if s.scalar(select(User.id).where(User.name == b.name.strip())):
                fail("يوجد عضو بنفس الاسم. أضف اسم العائلة للتمييز.")
            x = User(email=mail, name=b.name.strip(), role=b.role)
            s.add(x)
        elif x.role != b.role:
            if x.id == u.id:
                fail("لا يمكنك تغيير صلاحية حسابك")
            x.role = b.role
            audit(s, u.name, f"غيّر صلاحية {x.name} إلى {'مدير' if b.role == 'manager' else 'موظف'}")
        x.invite, x.invite_until, x.active = sha(t), now() + timedelta(days=7), True
        audit(s, u.name, f"أصدر رابط دخول لـ{x.name}")
        s.commit()
    host = req.headers.get("x-forwarded-host") or req.headers.get("host")
    return {"link": f"{req.headers.get('x-forwarded-proto', req.url.scheme)}://{host}/console#invite={t}"}


@api.post("/users/{id}/disable")
def disable(id: int, u=Depends(manager)):
    if id == u.id:
        fail("لا يمكنك إيقاف حسابك")
    with S() as s:
        x = get(s, User, id)
        x.active, x.invite = False, None
        for l in s.scalars(select(Login).where(Login.user_id == id)):
            s.delete(l)
        audit(s, u.name, f"أوقف حساب {x.name}")
        s.commit()
    return {"ok": True}
